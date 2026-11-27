"""Opportunities found from what's on the Mac (e.g. connect Notion to Claude Code)."""

import json

from helm import builder
from helm import opportunities as O
from helm.automations import AutomationSpec


def sig(**kw):
    base = {
        "apps": set(),
        "domains": set(),
        "claude_cli": True,
        "claude_app": False,
        "servers": set(),
    }
    return base | kw


def test_service_used_in_chrome_plus_claude_code_becomes_an_opportunity():
    found = O.find(sig(domains={"www.notion.so"}))
    assert [o["id"] for o in found] == ["claude_code_mcp:notion"]
    assert "Chrome" in found[0]["why"]


def test_nothing_when_already_connected_or_service_unused():
    assert O.find(sig(domains={"notion.so"}, servers={"notion"})) == []
    assert O.find(sig(domains={"github.com"})) == []


def test_claude_app_only_users_get_the_app_connector():
    found = O.find(sig(apps={"linear", "claude"}, claude_cli=False, claude_app=True))
    assert [o["id"] for o in found] == ["claude_app_connector:linear"]


def test_reads_only_server_names_from_claude_json(tmp_path):
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "Notion": {"headers": {"Authorization": "Bearer secret"}}
                },
                "projects": {"/x": {"mcpServers": {"linear": {}}}},
            }
        )
    )
    assert O._claude_code_servers(tmp_path) == {"notion", "linear"}
    assert O._claude_code_servers(tmp_path / "missing") == set()


def test_generate_offers_each_once_and_builds_offline(conn):
    conn.execute(
        "INSERT INTO sessions (started_at, planned_minutes, ends_at, target_active_seconds) VALUES (1,0,1,0)"
    )
    s = sig(domains={"notion.so", "linear.app"})
    ids = O.generate(conn, 1, s, now=10)
    assert len(ids) == 2
    assert O.generate(conn, 1, s, now=20) == []  # never offered twice
    d = builder.template_draft(conn, ids[0], {})
    spec = AutomationSpec.model_validate(d.raw)
    assert spec.trigger.type == "once"
    assert all(
        getattr(st, "verify", None) for st in spec.steps
    )  # every step is checked
    assert (
        "claude mcp add --transport http --scope user notion https://mcp.notion.com/mcp"
        in spec.steps[0].code
    )
    req, _, _ = builder.request_for_recommendation(conn, ids[0])
    assert "official MCP server" in req["build_goal"]
