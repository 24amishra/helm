"""Configuration and paths.

Layout (everything under one folder, ``~/helm`` by default, ``$HELM_HOME`` to override):

    ~/helm/config.yaml       hand-edited settings (optional; defaults below)
    ~/helm/never_watch.yaml  your never-watch list (edited by hand, the menu, or the CLI)
    ~/helm/data/             ALL activity data: helm.db (+ WAL), logs/. Gitignored.

``Stop & delete everything`` wipes ``data/`` only. Config and the never-watch list
survive on purpose: deleting your privacy preferences would make Helm *less* private
the next time you start it.
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field


def helm_home() -> Path:
    return Path(os.environ.get("HELM_HOME", Path.home() / "helm")).expanduser()


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Raw events older than this are deleted. Patterns/recommendations persist.
    retention_hours: float = Field(default=24, gt=0, le=24 * 7)
    # Default length of a watching session.
    session_minutes: int = Field(default=15, gt=0, le=8 * 60)
    # Quick test cycle (menu: "Start quick test", CLI: `helm session --quick`).
    # Same pipeline end to end, just shorter. Patterns need 3 repeats, so repeat something.
    test_session_minutes: int = Field(default=2, ge=1, le=5)
    # Global pause/resume hotkey. Modifiers: ctrl, option, cmd, shift. Key: a letter.
    hotkey: str = "ctrl+option+cmd+p"

    # Consultant mode: the ONE feature that uses a cloud model. It sends only your
    # profile.yaml (what you wrote) plus titles of recs you've already decided on.
    # Never events, window titles, files or domains. You approve each send.
    consultant_model: str = "claude-opus-5-5"
    consultant_effort: str = Field(default="high", pattern="^(low|medium|high|xhigh|max)$")
    consultant_max_searches: int = Field(default=8, ge=0, le=20)
    # File-system audit: counts always; folder NAMES (never file names) go to the
    # cloud agent only if you turn this on. More private by default.
    share_folder_names: bool = False
    # Technique library auto-refresh: every N days (0 = only when you ask). Runs only
    # while your role + apps match what you approved in a manual refresh; any change
    # to them asks again.
    techniques_refresh_days: int = Field(default=0, ge=0, le=30)
    # Builder: Claude custom-designs automations for this Mac. Shortcut names are
    # sent only if you allow it (they can be personal).
    share_shortcut_names: bool = False
    builder_effort: str = Field(default="high", pattern="^(low|medium|high|xhigh|max)$")
    # Persistent memory: none | mem0_local | mem0_platform (see memory.py)
    memory_backend: str = Field(default="mem0_local", pattern="^(none|mem0_local|mem0_platform)$")
    memory_model: str = "claude-opus-5-5"   # extracts/merges facts for mem0

    # Derived paths (not user-settable via YAML).
    @property
    def home(self) -> Path:
        return helm_home()

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "helm.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def never_watch_path(self) -> Path:
        return self.home / "never_watch.yaml"

    @property
    def profile_path(self) -> Path:
        return self.home / "profile.yaml"


def load_config() -> Config:
    path = Path(os.environ.get("HELM_CONFIG", helm_home() / "config.yaml"))
    if not path.exists():
        return Config()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return Config.model_validate(raw)
