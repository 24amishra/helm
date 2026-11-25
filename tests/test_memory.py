import json

import pytest

from helm import consultant, memory


class FakeBackend:
    def __init__(self):
        self.items = []
    def search(self, q, limit): return [i for i in self.items if any(w in i.lower() for w in q.lower().split())][:limit]
    def add(self, text, metadata): self.items.append(text)
    def all(self): return list(self.items)
    def wipe(self): self.items.clear()


def test_recall_merges_facts_and_learned_memories(conn):
    conn.execute("INSERT INTO recommendations (source, play_id, text, score, created_at, details) "
                 "VALUES ('consultant','x','t',1,0,'{\"title\": \"Use Raycast\"}')")
    consultant.decide(conn, 1, "denied", note="no new apps", not_useful=True)
    b = FakeBackend()
    memory.remember(b, memory.decision_text(conn, 1, "denied", "no new apps", True), "decision")
    b.add("User prefers keyboard shortcuts over clicking", {})
    got = memory.recall(conn, b, "keyboard apps")
    assert any("Raycast" in g and "no new apps" in g for g in got)       # fact from history
    assert "User prefers keyboard shortcuts over clicking" in got        # learned memory
    assert len(got) == len(set(got))


def test_memory_failures_never_break_the_agent(conn):
    class Broken(FakeBackend):
        def search(self, q, limit): raise RuntimeError("down")
        def add(self, t, m): raise RuntimeError("down")
    memory.remember(Broken(), "x", "k")                                   # swallowed
    assert isinstance(memory.recall(conn, Broken(), "q"), list)


def test_memories_reach_consultant_payload(conn):
    from helm.profile import Profile
    p = consultant.build_payload(Profile(role="teacher", apps=["Chrome"]), [], None,
                                 memories=["User avoids paid tools"])
    assert "what_helm_remembers" in p and "avoids paid tools" in p


def test_mem0_guard_and_param_stripping():
    from helm import memory_mem0 as mm
    pytest.importorskip("mem0")
    assert mm.telemetry_off()
    b = mm.Mem0Backend.__new__(mm.Mem0Backend)
    with pytest.raises(ValueError):
        b.add("files are in /Users/me/Documents", {})
    with pytest.raises(ValueError):
        b.add("email me at a@b.com", {})
    from mem0.configs.llms.anthropic import AnthropicConfig
    llm = mm.HelmAnthropicLLM.__new__(mm.HelmAnthropicLLM)
    llm.config = AnthropicConfig(model="claude-opus-5-5", max_tokens=100)
    params = llm._get_supported_params(messages=[])
    assert "temperature" not in params and "top_p" not in params and params["max_tokens"] == 100
