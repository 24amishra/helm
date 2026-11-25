"""Single source of truth for every structure Helm persists or hands between stages.

    collectors  produce  Event           (Phase 2)
    detectors   produce  Detection       (Phase 3)
    ranker      produces Recommendation  (Phase 4)
    fixes       produce  Automation      (Phase 5)

Phase 1 defines the app state machine and the Event contract (so the DB-level
capture guard can be built and tested before any collector exists).
``extra="forbid"`` everywhere: an unexpected field is a contract violation, and for
Event it's also a privacy guard: a collector can't sneak in a ``content`` field.
"""
from __future__ import annotations

import time
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


StateName = Literal["off", "watching", "paused"]
# user   = you clicked Pause / ran `helm pause`
# hotkey = you pressed the global hotkey
# never_watch = auto-pause: a never-watch app, site, or private window is in front.
#               Auto-resumes when you leave it. A user pause never auto-resumes.
# interrupted = Helm quit/crashed mid-session; the session keeps its active minutes
#               and you resume it (never resumed automatically).
PauseReason = Literal["user", "hotkey", "never_watch", "interrupted"]


class AppState(_Model):
    state: StateName = "off"
    session_id: Optional[int] = None
    pause_reason: Optional[PauseReason] = None
    paused_at: Optional[float] = None
    # What triggered an auto-pause, as shown in the menu. App name, or a generic
    # label for sites/private windows. Never a URL.
    blocked_by: Optional[str] = None

    @model_validator(mode="after")
    def _consistent(self) -> "AppState":
        if self.state == "off":
            if self.session_id is not None or self.pause_reason or self.paused_at is not None:
                raise ValueError("off state carries no session or pause info")
        else:
            if self.session_id is None:
                raise ValueError(f"{self.state} requires a session_id")
        if self.state == "watching" and (self.pause_reason or self.paused_at is not None or self.blocked_by):
            raise ValueError("watching state carries no pause info")
        if self.state == "paused" and (self.pause_reason is None or self.paused_at is None):
            raise ValueError("paused state requires pause_reason and paused_at")
        if self.blocked_by and self.pause_reason != "never_watch":
            raise ValueError("blocked_by only applies to never_watch pauses")
        return self


EventKind = Literal[
    "app_focus",         # frontmost app changed
    "window_title",      # focused window title changed (sanitized)
    "file_event",        # created/moved/renamed in watched folders
    "browser_nav",       # domain + coarse path type only
    "menu_action",       # e.g. Export, Save As
    "clipboard_change",  # change counter ticked. NEVER content.
    "shell_command",     # hashed command + first token (zsh history, analysis time)
    "idle",              # user idle/active boundary
    "clicks",            # mouse-click COUNT in the frontmost app since the last flush. No positions.
    "fs_audit",          # (reserved) folder-structure audit marker
]


class Event(_Model):
    kind: EventKind
    ts: float = Field(default_factory=time.time)
    app: Optional[str] = None  # bundle id of the frontmost app
    # Small, metadata-only payload. Each collector's allowed keys are enforced
    # by its own model in Phase 2; here it's just bounded.
    data: dict[str, str | int | float | bool | None] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _bounded(self) -> "Event":
        if len(self.data) > 12:
            raise ValueError("event payload too large; metadata only")
        for k, v in self.data.items():
            if isinstance(v, str) and len(v) > 300:
                raise ValueError(f"event field {k!r} too long; metadata only")
        return self
