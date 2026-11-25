"""Your Anthropic API key: stored only in ~/helm/.env (owner-only file, gitignored).

HELM never shows the key back (only its last 4 characters) and never logs it.
Without a key HELM still watches, finds habits and makes on-device suggestions;
Claude is needed for personalized ideas and for designing automations.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

KEY = "ANTHROPIC_API_KEY"
_SHAPE = re.compile(r"^sk-ant-[A-Za-z0-9_\-]{20,300}$")


def env_path(home: Path) -> Path:
    return home / ".env"


def _read_file_key(home: Path) -> str:
    p = env_path(home)
    if not p.exists():
        return ""
    for line in p.read_text(encoding="utf-8").splitlines():
        k, _, v = line.strip().partition("=")
        if k.strip() == KEY:
            return v.strip().strip('"').strip("'")
    return ""


def status(home: Path) -> dict:
    """{connected, source: file|shell|none, hint: '…abcd'}: never the key itself."""
    k = _read_file_key(home)
    src = "file" if k else ("shell" if os.environ.get(KEY) else "none")
    k = k or os.environ.get(KEY, "")
    return {
        "connected": bool(k),
        "source": src,
        "hint": ("…" + k[-4:]) if len(k) >= 8 else "",
    }


def _write(home: Path, key: str | None) -> None:
    p = env_path(home)
    lines = [
        l
        for l in (p.read_text(encoding="utf-8").splitlines() if p.exists() else [])
        if l.strip().partition("=")[0].strip() != KEY
    ]
    if key:
        lines.append(f"{KEY}={key}")
    home.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp, p)
    os.chmod(p, 0o600)


def check_key(key: str) -> None:
    """Cheap check that the key works (lists models; costs nothing). Raises ValueError with a plain reason."""
    import anthropic

    try:
        anthropic.Anthropic(api_key=key, max_retries=1, timeout=15).models.list(limit=1)
    except anthropic.AuthenticationError:
        raise ValueError(
            "Anthropic says this key isn't valid. Copy it again from console.anthropic.com."
        )
    except anthropic.PermissionDeniedError:
        raise ValueError("This key doesn't have permission to use the API.")
    except (anthropic.APIConnectionError, anthropic.APITimeoutError):
        raise ValueError("Couldn't reach Anthropic to check the key. Are you online?")


def save(home: Path, key: str, verify: bool = True) -> dict:
    key = (key or "").strip()
    if not _SHAPE.match(key):
        raise ValueError(
            "That doesn't look like an Anthropic API key (it starts with “sk-ant-”)."
        )
    if verify:
        check_key(key)
    _write(home, key)
    os.environ[KEY] = key  # take effect now, without restarting HELM
    return status(home)


def remove(home: Path) -> dict:
    had = _read_file_key(home)
    _write(home, None)
    if had and os.environ.get(KEY) == had:
        os.environ.pop(KEY, None)
    return status(home)
