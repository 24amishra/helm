"""Every automation's code is visible on disk; HELM's own source location is shown."""

import pytest
from test_automations import PROF, fhome  # noqa: F401  (fixture)

from helm import automations as am
from helm import code_export as CE
from helm import opportunities as O
from helm.api import Api
from helm.automations import AutomationSpec


@pytest.mark.usefixtures("fhome")
def test_install_writes_a_readable_copy_and_undo_marks_it(conn, monkeypatch):
    spec = AutomationSpec.model_validate(O.template("claude_code_mcp:notion"))
    monkeypatch.setattr(am, "verify", lambda spec, prof: [])
    aid = am.install(conn, spec, PROF, approve_system_changes=False)
    w = CE.where(aid, spec)
    assert w["folder"].endswith(f"automations/{aid}-connect-notion-to-claude-code")
    assert {
        "README.md",
        "spec.json",
        "step1.zsh",
        "step1.undo.zsh",
        "step1.check.zsh",
        "step2.terminal.zsh",
        "step2.check.zsh",
    } <= set(w["files"])
    readme = (CE.folder_for(aid, spec.title) / "README.md").read_text()
    assert (
        "claude mcp add" not in readme and "step1.zsh" in readme and "pinned" in readme
    )
    assert any(f["path"] == "~/.claude.json" for f in w["footprint"])
    am.undo_everything(conn, aid)
    assert "Undone" in (CE.folder_for(aid, spec.title) / "README.md").read_text()


def test_reveal_only_opens_known_places(cfg, monkeypatch):
    api = Api(cfg, lambda *a: None, lambda *a: None)
    with pytest.raises(ValueError):
        api.m_reveal("/etc/passwd")
    src = api.m_where()
    assert src["package"].endswith("src/helm") or src["package"].endswith("helm")
