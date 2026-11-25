from helm import privacy
from helm.privacy import NeverWatch


def nw(home):
    return NeverWatch.load(home / "never_watch.yaml")


def test_defaults_block_password_managers_and_messages(home):
    n = nw(home)
    assert n.check(bundle_id="com.apple.Passwords", app_name="Passwords") == "Passwords"
    assert n.check(bundle_id="com.1password.1password", app_name="1Password")
    assert n.check(bundle_id="com.apple.MobileSMS", app_name="Messages")
    assert n.check(bundle_id="com.google.Chrome", app_name="Google Chrome") is None


def test_domains_subdomains_keywords(home):
    n = nw(home)
    assert n.domain_blocked("mail.google.com")
    assert n.domain_blocked("secure.chase.com")
    assert n.domain_blocked("www.mycreditunionbank.org")      # keyword
    assert not n.domain_blocked("github.com")
    assert not n.domain_blocked("google.com")                 # only mail.google.com is blocked
    assert not n.domain_blocked("notchase.com")


def test_labels_never_leak_domain(home):
    assert nw(home).check(domain="chase.com") == "a never-watch site"
    assert nw(home).check(bundle_id="com.google.Chrome", private_window=True) == "a private window"


def test_user_additions_roundtrip(home):
    p = home / "never_watch.yaml"
    privacy.add_entry(p, "apps", "Signal")
    privacy.add_entry(p, "domains", "MySchool.edu")
    privacy.add_entry(p, "apps", "signal")  # dedupe, case-insensitive
    n = NeverWatch.load(p)
    assert n.check(app_name="Signal") and n.domain_blocked("canvas.myschool.edu")
    assert p.read_text().count("Signal") == 1
    assert privacy.remove_entry(p, "apps", "SIGNAL")
    assert not NeverWatch.load(p).check(app_name="Signal")
