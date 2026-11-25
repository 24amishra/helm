"""Reduce a full URL to (domain, coarse page type). The full URL is never stored.

Pure functions; tested in tests/test_capture.py.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

# domain (or suffix) -> page type, checked before path heuristics
DOMAIN_TYPES = {
    "docs.google.com": None,  # decided by path below
    "mail.google.com": "email",
    "calendar.google.com": "calendar",
    "drive.google.com": "files",
    "claude.ai": "ai-chat",
    "chatgpt.com": "ai-chat",
    "gemini.google.com": "ai-chat",
    "perplexity.ai": "ai-search",
    "stackoverflow.com": "q-and-a",
    "youtube.com": "video",
    "linkedin.com": "social",
    "x.com": "social",
    "twitter.com": "social",
    "reddit.com": "forum",
    "news.ycombinator.com": "forum",
    "notion.so": "notes",
    "figma.com": "design",
    "localhost": "local-dev",
    "127.0.0.1": "local-dev",
}

GITHUB_TYPES = {"pull": "pull-request", "pulls": "pull-requests", "issues": "issues",
                "actions": "ci", "blob": "code", "tree": "code", "commit": "commit",
                "compare": "compare", "settings": "settings"}


def reduce_url(url: str) -> tuple[str, str] | None:
    """('github.com', 'pull-request'), or None for non-web pages (chrome://, file://)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    domain = parts.hostname.lower()
    if domain.startswith("www."):
        domain = domain[4:]
    segs = [s for s in parts.path.split("/") if s]
    query = parse_qs(parts.query)

    if domain == "github.com":
        if not segs:
            return domain, "home"
        if len(segs) >= 3:
            return domain, GITHUB_TYPES.get(segs[2], "repo")
        return domain, "repo" if len(segs) == 2 else "profile"
    if domain == "docs.google.com":
        kind = segs[0] if segs else ""
        return domain, {"document": "doc-edit", "spreadsheets": "sheet-edit",
                        "presentation": "slides-edit", "forms": "form"}.get(kind, "docs")
    if domain in DOMAIN_TYPES and DOMAIN_TYPES[domain]:
        if domain == "youtube.com" and segs[:1] == ["results"]:
            return domain, "search"
        return domain, DOMAIN_TYPES[domain]
    if domain.startswith("docs.") or domain.startswith("developer.") or "docs" in segs[:2]:
        return domain, "docs"
    if "q" in query or "query" in query or segs[:1] == ["search"]:
        return domain, "search"
    if not segs:
        return domain, "home"
    return domain, "page"
