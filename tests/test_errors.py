import json

from pydantic import ValidationError

from helm import actions, builder
from helm.consultant import ConsultError
from helm.errors import friendly, one_line

from test_automations import PROF, fhome, tool_input  # noqa: F401


def test_friendly_messages_by_kind():
    f = friendly(ConsultError("Anthropic account spend limit reached: …", "spend_limit"))
    assert "limit" in f["title"].lower() and not f["can_retry"] and "Console" in f["message"]
    f = friendly(ConsultError("couldn't reach the Anthropic API (network)", "network"))
    assert "offline" in f["title"] and f["can_retry"]
    assert "safety checks" in friendly(ConsultError("x", "rejected"), "this automation")["message"]
    try:
        actions.Manual(instruction="x" * 5000)
    except ValidationError as e:
        f = friendly(e)
        assert "string_too_long" not in f["title"] + f["message"] and "string_too_long" in f["detail"]
    assert one_line(RuntimeError("boom")).startswith("Something went wrong")


def test_long_manual_steps_are_split_not_rejected(fhome):  # noqa: F811
    long = " ".join(f"Sentence number {i} explains a detail of signing in and why it matters." for i in range(40))
    inp = tool_input(trigger_type="manual", needs_input=[], steps=[
        {"action": "open_apps", "params_json": '{"apps": ["Notes"]}'},
        {"action": "manual", "params_json": json.dumps({"instruction": long})}])
    assert builder.check_draft(inp, PROF) is None                          # repaired, accepted
    raw = builder._raw_from_tool(inp)
    manual = [s for s in raw["steps"] if s["action"] == "manual"]
    assert len(manual) >= 2 and all(len(s["instruction"]) <= builder.MANUAL_MAX for s in manual)
    assert " ".join(s["instruction"] for s in manual) == long               # nothing lost


def test_repair_never_changes_what_actions_do():
    raw = {"title": "t" * 300, "trigger": {"type": "manual"},
           "steps": [{"action": "move_files_rule", "source": "Downloads", "dest": "Documents/X" * 50}]}
    out = builder.repair(raw)
    assert out["steps"] == raw["steps"] and len(out["title"]) == 98


def test_reference_tells_claude_the_limits():
    ref = actions.library_reference()
    assert "max 1000 chars" in ref and "max 10 items" in ref


def test_validation_feedback_to_claude_is_compact(fhome):  # noqa: F811
    bad = tool_input(trigger_type="manual", needs_input=[], steps=[{"action": "open_urls", "params_json": '{"urls": ["http://x.example"]}'}])
    msg = builder.check_draft(bad, PROF)
    assert "steps.0" in msg and "input_value" not in msg
