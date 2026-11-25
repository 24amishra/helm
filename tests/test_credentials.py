"""The Anthropic key: stored owner-only in ~/helm/.env, never shown back, other lines kept."""
import os
import stat

import pytest

from helm import credentials as C

KEY = "sk-ant-api03-" + "x" * 40 + "WXYZ"


@pytest.fixture(autouse=True)
def no_env_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_save_is_owner_only_keeps_other_lines_and_never_echoes(home):
    (home / ".env").write_text("OTHER=1\nANTHROPIC_API_KEY=old\n")
    st = C.save(home, KEY, verify=False)
    assert st == {"connected": True, "source": "file", "hint": "…WXYZ"}
    text = (home / ".env").read_text()
    assert "OTHER=1" in text and text.count("ANTHROPIC_API_KEY") == 1 and KEY in text
    assert stat.S_IMODE(os.stat(home / ".env").st_mode) == 0o600
    assert os.environ["ANTHROPIC_API_KEY"] == KEY            # works without restarting
    assert KEY not in str(C.status(home))


@pytest.mark.parametrize("bad", ["", "hello", "sk-proj-abc", "sk-ant-short", "sk-ant-" + "x" * 30 + "\nEVIL=1"])
def test_rejects_things_that_arent_keys(home, bad):
    with pytest.raises(ValueError):
        C.save(home, bad, verify=False)
    assert not (home / ".env").exists()


def test_remove(home):
    C.save(home, KEY, verify=False)
    assert C.remove(home)["connected"] is False
    assert "ANTHROPIC_API_KEY" not in os.environ
