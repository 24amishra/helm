"""Your work profile: the ONLY thing consultant mode sends to the cloud.

You write it, you can read it, and `helm consult` shows the exact text before
sending. Keep names, clients, and anything sensitive out of it.
"""
from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

TEMPLATE = """\
# Helm work profile. Consultant mode sends THIS FILE ONLY to the cloud model
# (plus titles of recommendations you've already approved/denied, so it doesn't
# repeat itself). It never sends what Helm observed. `helm consult --dry-run`
# shows exactly what would go out. Leave out names, clients and anything private.

role: Student developer building AI agents and small tools (Python, TypeScript) on macOS

apps:
  - Google Chrome
  - VS Code
  - Claude Code
  - Terminal
  - Wispr Flow

typical_day: >
  Coding in VS Code and Claude Code, running and testing things in Terminal,
  researching and reading docs in Chrome, dictating with Wispr Flow.

# What feels repetitive or slow? The more concrete, the better the advice.
repetitive_tasks: ""

goals: >
  Find out what current AI and workflow automations could restructure how I work.
  I don't know what's possible yet; tell me what people like me are adopting.

constraints:
  - macOS
  - Prefer free or cheap tools
  - Nothing that records my screen or keystrokes

# Things you already use or never want suggested.
dont_recommend: []
"""


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    role: str = Field(min_length=3, max_length=500)
    apps: list[str] = Field(min_length=1, max_length=40)
    typical_day: str = Field(default="", max_length=2000)
    repetitive_tasks: str = Field(default="", max_length=2000)
    goals: str = Field(default="", max_length=2000)
    constraints: list[str] = Field(default_factory=list, max_length=20)
    dont_recommend: list[str] = Field(default_factory=list, max_length=50)


def ensure_profile(path: Path) -> bool:
    """Create the template if missing. Returns True if it was just created."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TEMPLATE, encoding="utf-8")
    return True


def load_profile(path: Path) -> Profile:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    # YAML turns blank values into None; treat them as empty.
    raw = {k: v for k, v in raw.items() if v is not None}
    return Profile.model_validate(raw)
