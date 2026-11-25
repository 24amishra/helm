"""Never-watch list: decides when capture must auto-pause.

Built-in defaults always apply (you can add to them, not remove them, from the
YAML; editing this file is the deliberate way to change a default). Your
additions live in ``~/helm/never_watch.yaml``:

    apps:     [Signal, com.example.someapp]   # app name or bundle id, case-insensitive
    domains:  [mybank.com]                    # matches the domain and all subdomains
    keywords: [therapy]                       # matches any domain containing the word

When in doubt, block. A false positive costs a few minutes of observation; a
false negative records something you didn't want recorded.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

DEFAULT_APPS = {
    # password managers
    "com.apple.passwords", "com.apple.keychainaccess", "com.1password.1password",
    "com.agilebits.onepassword7", "com.bitwarden.desktop", "org.keepassxc.keepassxc",
    "com.lastpass.lastpass", "com.dashlane.dashlanephonefinal",
    "passwords", "keychain access", "1password", "1password 7", "bitwarden", "keepassxc",
    "lastpass", "dashlane",
    # personal messaging
    "com.apple.mobilesms", "messages", "com.apple.facetime", "facetime",
}

DEFAULT_DOMAINS = {
    # email (in-browser mail: subjects/senders show up in titles)
    "mail.google.com", "outlook.live.com", "outlook.office.com", "outlook.office365.com",
    "mail.yahoo.com", "icloud.com", "proton.me", "mail.proton.me",
    # password managers on the web
    "1password.com", "bitwarden.com", "lastpass.com",
    # money
    "paypal.com", "venmo.com", "cash.app", "chase.com", "wellsfargo.com",
    "bankofamerica.com", "capitalone.com", "americanexpress.com", "discover.com",
    "citi.com", "usbank.com", "schwab.com", "fidelity.com", "vanguard.com",
    "robinhood.com", "coinbase.com", "irs.gov", "studentaid.gov",
    # health
    "mychart.com", "mychart.org", "patient.portal", "healthcare.gov",
}

# Any domain containing one of these words is blocked.
DEFAULT_KEYWORDS = {"bank", "banking", "creditunion", "mychart", "patient", "health",
                    "medical", "pharmacy", "insurance", "tax", "login", "signin", "auth",
                    "account", "password", "therapy"}


@dataclass
class NeverWatch:
    apps: set[str] = field(default_factory=set)
    domains: set[str] = field(default_factory=set)
    keywords: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, path: Path) -> "NeverWatch":
        user = {}
        if path.exists():
            user = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        norm = lambda xs: {str(x).strip().lower() for x in (xs or []) if str(x).strip()}
        return cls(
            apps=DEFAULT_APPS | norm(user.get("apps")),
            domains=DEFAULT_DOMAINS | norm(user.get("domains")),
            keywords=DEFAULT_KEYWORDS | norm(user.get("keywords")),
        )

    def app_blocked(self, bundle_id: str | None, name: str | None) -> bool:
        return any(x and x.lower() in self.apps for x in (bundle_id, name))

    def domain_blocked(self, domain: str | None) -> bool:
        if not domain:
            return False
        d = domain.lower().strip(".")
        if d.startswith("www."):
            d = d[4:]
        parts = d.split(".")
        if any(".".join(parts[i:]) in self.domains for i in range(len(parts))):
            return True
        return any(k in d for k in self.keywords)

    def check(self, *, bundle_id: str | None = None, app_name: str | None = None,
              domain: str | None = None, private_window: bool = False) -> Optional[str]:
        """Return a short label for the menu if capture must pause, else None.

        Labels never contain the domain: "a never-watch site", not "chase.com".
        """
        if self.app_blocked(bundle_id, app_name):
            return app_name or bundle_id or "a never-watch app"
        if private_window:
            return "a private window"
        if self.domain_blocked(domain):
            return "a never-watch site"
        return None


def add_entry(path: Path, kind: str, value: str) -> None:
    assert kind in ("apps", "domains", "keywords")
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
    items = list(data.get(kind) or [])
    if value.lower() not in {str(i).lower() for i in items}:
        items.append(value)
    data[kind] = items
    _write(path, data)


def remove_entry(path: Path, kind: str, value: str) -> bool:
    if not path.exists():
        return False
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = list(data.get(kind) or [])
    kept = [i for i in items if str(i).lower() != value.lower()]
    data[kind] = kept
    _write(path, data)
    return len(kept) != len(items)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".yaml.tmp")
    header = "# Helm never-watch list. Built-in defaults (password managers, email, banking,\n" \
             "# health) always apply on top of this. See src/helm/privacy.py.\n"
    body = {k: data.get(k) or [] for k in ("apps", "domains", "keywords")}
    tmp.write_text(header + yaml.safe_dump(body, sort_keys=False), encoding="utf-8")
    tmp.replace(path)
