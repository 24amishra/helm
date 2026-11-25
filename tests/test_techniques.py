"""Phase C: technique library: seed, signals, retrieval, refresh, agent integration."""
import json

import pytest

from helm import agent_context, consultant, fs_audit, maintenance, state, techniques as tq
from helm.cli import analyze_and_save
from helm.profile import Profile

from test_agent_pipeline import record
from test_patterns import download_and_file, lookup_loop
from test_phase_b import make_tree


def prof(role="Student developer building AI agents", apps=("VS Code", "Google Chrome")):
    return Profile(role=role, apps=list(apps))


def test_seed_is_valid_and_unique():
    seed = tq.load_seed()
    assert len(seed) >= 25 and len({t.id for t in seed}) == len(seed)
    assert all(set(t.signals) <= set(tq.SIGNALS) for t in seed)
    roles = {r for t in seed for r in t.for_roles}
    assert {"teacher", "smb", "developer"} <= roles      # not just developer tips


def test_roles_from_profile():
    assert "teacher" in tq.roles_from_profile("High school teacher")
    assert "smb" in tq.roles_from_profile("I own a small bakery business")
    assert tq.roles_from_profile("x") == {"all"}
    assert tq.roles_from_profile("Student developer building AI agents") == {"all", "student", "developer"}


def test_retrieval_is_driven_by_evidence_and_role():
    lib = tq.load_seed()
    got = [t.id for _, t in tq.retrieve(lib, {"downloads_clutter"}, {"all"}, set(), set())]
    assert got[:2] == ["auto-file-downloads", "archive-old-downloads"] or set(got[:2]) == {"auto-file-downloads", "archive-old-downloads"}
    teacher = [t.id for _, t in tq.retrieve(lib, {"copy_between_apps"}, {"all", "teacher"}, set(), set())]
    dev = [t.id for _, t in tq.retrieve(lib, {"copy_between_apps"}, {"all", "developer"}, set(), set())]
    assert "classroom-comment-bank" in teacher and "classroom-comment-bank" not in dev
    assert tq.retrieve(lib, set(), {"all"}, set(), set()) == []                # no evidence → nothing
    excl = [t.id for _, t in tq.retrieve(lib, {"copy_between_apps"}, {"all"}, set(), set(), exclude={"Raycast"})]
    assert "clipboard-history" not in excl                                     # dont_recommend respected


@pytest.fixture
def session_ctx(conn, home):
    make_tree(home)
    state.start(conn, 15, now=1)
    fs_audit.save(conn, 1, fs_audit.audit(home))
    record(conn, lookup_loop(2, 4) + download_and_file(1000, 2))
    state.stop(conn, now=2000)
    analyze_and_save(conn, 1)
    return agent_context.build(conn, 1)


def test_signals_from_real_context(session_ctx):
    sig = tq.signals_from_context(session_ctx)
    assert {"downloads_clutter", "desktop_screenshots", "leftover_installers", "download_then_file",
            "copy_between_apps", "pdf_heavy"} <= sig


def test_payload_includes_retrieved_techniques_and_refs(conn, session_ctx, home):
    payload, refs = consultant.prepare(conn, prof(), session_ctx, home)
    assert "technique_library" in payload and "technique:auto-file-downloads" in refs
    assert "technique:auto-file-downloads" in payload
    assert payload.count("technique:") <= 2 * tq.TOP_K + 5   # bounded


def test_technique_ref_alone_does_not_count_as_grounded(conn, session_ctx, home):
    from test_consultant import rec
    _, refs = consultant.prepare(conn, prof(), session_ctx, home)
    only_tech = lambda pl: ([rec("Only a technique", based_on="observed_session",
                                 evidence_refs=["technique:auto-file-downloads"])], {})
    with pytest.raises(consultant.ConsultError):
        consultant.run_consult(conn, "p", "m", only_tech, session_id=1, ref_set=refs)
    pat = sorted(r for r in refs if r.startswith("pattern:"))[0]
    ok = lambda pl: ([rec("Grounded + technique", based_on="observed_session",
                          evidence_refs=[pat, "technique:auto-file-downloads"])], {})
    assert consultant.run_consult(conn, "p", "m", ok, session_id=1, ref_set=refs)


def test_local_recs_use_library_how_to(conn, session_ctx):
    recs = [json.loads(r[0]) for r in conn.execute("SELECT details FROM recommendations")]
    with_tech = [r for r in recs if r.get("technique")]
    assert with_tech, recs
    assert any("technique:" in x for r in with_tech for x in r["evidence_refs"])
    assert all(r["setup_steps"][0] != "Review this suggestion; HELM will offer to set it up (install flow coming)."
               for r in with_tech)


def good_raw(i=0, **kw):
    base = dict(id=f"new-trick-{i}", title=f"Brand new trick number {i}", summary="s", for_roles=["all"],
                apps=[], categories=[], signals=["email_heavy"], steps=["do it"], tools=["X"],
                helm_actions=[], cost="free", data_leaves_mac=False, minutes_saved_per_week=5,
                setup_minutes=1, sources=["https://example.com/trick"])
    base.update(kw)
    return base


def test_refresh_validates_dedupes_and_survives_purge(cfg, home):
    raw = [good_raw(0), good_raw(1, sources=[]),                       # unsourced → rejected
           good_raw(2, signals=["mind_reading"]),                      # unknown signal → rejected
           good_raw(3, title="Auto-file downloads the moment they land"),  # dup of seed title
           good_raw(4, id="Bad ID!")]                                  # bad slug → rejected
    res = tq.refresh(home, "payload", lambda pl: (raw, {"input_tokens": 1}))
    assert [t.id for t in res["added"]] == ["new-trick-0"] and res["invalid"] == 3
    assert tq.refresh(home, "payload", lambda pl: (raw, {}))["added"] == []   # idempotent
    lib_ids = {t.id for t in tq.load_library(home)}
    assert "new-trick-0" in lib_ids
    maintenance.purge_everything(cfg)                                   # knowledge isn't activity data
    assert "new-trick-0" in {t.id for t in tq.load_library(home)}
    assert tq.last_refresh(home)["added"] == []


def test_refresh_payload_is_role_and_apps_only():
    p = tq.refresh_payload(prof(), tq.load_seed())
    assert "Student developer" in p and "already_in_library" in p
    assert tq.approval_key(prof()) == tq.approval_key(prof())
    assert tq.approval_key(prof()) != tq.approval_key(prof(apps=("Excel",)))


def test_corrupt_catalog_entry_never_breaks_library(home):
    p = tq.catalog_path(home)
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps([{"id": "broken"}, {**good_raw(9), "origin": "refresh", "added": "2026-11-23"}]))
    ids = {t.id for t in tq.load_library(home)}
    assert "new-trick-9" in ids and "broken" not in ids


def test_dev_tips_need_coding_evidence(session_ctx):
    from helm.techniques import for_context
    refs = [t["ref"] for t in for_context(session_ctx, prof(), tq.load_seed())]
    assert "technique:vscode-tasks" not in refs   # a Chrome/Stack Overflow loop isn't coding time


def test_search_pages_are_not_renavigation():
    from helm.patterns import known_recipes, tokenize
    kinds = {(p.kind, p.tokens) for p in known_recipes(tokenize(lookup_loop(0, 5)))}
    assert not any(k == "renavigation" and "search" in t[0] for k, t in kinds)
