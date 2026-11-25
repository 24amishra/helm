"""Turn failures into plain-language messages people can act on.

Every user-facing surface (window, menu, CLI) goes through `friendly(exc)`. The
technical detail is kept (collapsed in the UI, in the log), never shown as the
headline.
"""
from __future__ import annotations

from typing import Optional


def friendly(exc: BaseException, doing: str = "this") -> dict:
    """→ {title, message, detail, can_retry}"""
    from pydantic import ValidationError

    detail = str(exc)[:1500]
    kind = getattr(exc, "kind", None)
    msgs = {
        "credentials": ("HELM can't reach Claude yet",
                        "Connect Claude with your Anthropic API key in Privacy & settings → Claude, then try again.", False),
        "spend_limit": ("Your Claude usage limit is reached",
                        "Your Anthropic account hit its spend limit. Raise it in the Claude Console "
                        "(Settings → Limits) or wait for it to reset.", False),
        "rate_limit": ("Claude is busy right now", "Too many requests at once. Wait a minute and try again.", True),
        "network": ("You seem to be offline", "HELM couldn't reach Claude. Check your connection and try again.", True),
        "refused": ("Claude couldn't help with this one", "It declined this request. Try describing it differently.", True),
        "rejected": (f"HELM couldn't finish designing {doing}",
                     "Claude's design didn't pass HELM's safety checks, even after it was asked to fix it. "
                     "Nothing was installed. Trying again usually works.", True),
        "incomplete": ("Claude didn't finish", "The answer came back incomplete. Try again.", True),
        "api": ("Something went wrong talking to Claude", "It's usually temporary. Try again in a moment.", True),
    }
    if kind in msgs:
        t, m, r = msgs[kind]
        return {"title": t, "message": m, "detail": detail, "can_retry": r}
    if isinstance(exc, ValidationError):
        return {"title": f"HELM couldn't finish designing {doing}",
                "message": "The design didn't pass HELM's checks. Nothing was installed. Trying again usually works.",
                "detail": detail, "can_retry": True}
    if isinstance(exc, (PermissionError,)):
        return {"title": "HELM doesn't have access", "message": "macOS blocked access to a folder. Grant it in "
                "Privacy & settings → Permissions, then try again.", "detail": detail, "can_retry": True}
    return {"title": "Something went wrong", "message": "Nothing was changed. You can try again.",
            "detail": detail, "can_retry": True}


def one_line(exc: BaseException, doing: str = "this") -> str:
    f = friendly(exc, doing)
    return f"{f['title']}. {f['message']}"
