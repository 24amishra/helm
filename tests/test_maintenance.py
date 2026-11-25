import pytest

from helm import maintenance, privacy, state
from helm.db import connect, read_state, record_event
from helm.schema import Event


def test_prune_deletes_only_old_raw_events(conn):
    state.start(conn, 60, now=0)
    for ts in (0, 10, 90_000, 100_000):
        record_event(conn, Event(kind="idle", ts=ts))
    conn.execute("INSERT INTO detections (session_id, recipe_id, confidence, minutes_per_week, evidence, created_at)"
                 " VALUES (1, 'r', 0.9, 5, '{}', 0)")
    n = maintenance.prune(conn, 24, now=100_000)
    assert n == 2  # ts 0 and 10 are > 24h old
    assert [r[0] for r in conn.execute("SELECT ts FROM events ORDER BY ts")] == [90_000, 100_000]
    assert conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0] == 1  # patterns persist


def test_purge_stops_and_deletes_data_keeps_prefs(cfg):
    privacy.add_entry(cfg.never_watch_path, "apps", "Signal")
    (cfg.home / "config.yaml").write_text("retention_hours: 12\n")
    with connect(cfg.db_path) as conn:
        state.start(conn, 15)
        record_event(conn, Event(kind="app_focus", app="x"))
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    (cfg.log_dir / "helm.log").write_text("x")

    removed = maintenance.purge_everything(cfg)
    assert "helm.db" in removed and "logs/helm.log" in removed
    assert not cfg.data_dir.exists()
    assert cfg.never_watch_path.exists() and (cfg.home / "config.yaml").exists()

    with connect(cfg.db_path) as conn:  # fresh, empty, off
        assert read_state(conn).state == "off"
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_purge_refuses_unmarked_folder(cfg):
    cfg.data_dir.mkdir(parents=True)
    (cfg.data_dir / "important.txt").write_text("not ours")
    with pytest.raises(RuntimeError):
        maintenance.purge_everything(cfg)
    assert (cfg.data_dir / "important.txt").exists()


def test_purge_is_idempotent(cfg):
    assert maintenance.purge_everything(cfg) == []
