"""Every macOS call Helm makes to observe, in one file (the Windows port swaps this).

Read-only. Each probe returns metadata and fails soft (None) when a permission
is missing, so capture degrades instead of crashing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from AppKit import NSAppleScript, NSPasteboard, NSWorkspace
from Quartz import (CGEventSourceSecondsSinceLastEventType, kCGAnyInputEventType,
                    kCGEventSourceStateCombinedSessionState)

CHROME_ID = "com.google.Chrome"

# `with timeout`: a hung Chrome must never stall capture (AppleEvents default to 2 min).
_CHROME_SCRIPT = """
with timeout of 1 second
    tell application id "com.google.Chrome"
        if (count of windows) = 0 then return ""
        return (mode of front window) & linefeed & (URL of active tab of front window)
    end tell
end timeout
"""
AX_TIMEOUT_S = 0.25  # an unresponsive app must never stall capture


@dataclass
class Snapshot:
    bundle_id: Optional[str]
    app_name: Optional[str]
    pid: Optional[int]
    idle_s: float
    clipboard_count: int


def snapshot() -> Snapshot:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    idle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGAnyInputEventType)
    return Snapshot(
        bundle_id=app.bundleIdentifier() if app else None,
        app_name=app.localizedName() if app else None,
        pid=app.processIdentifier() if app else None,
        idle_s=float(idle),
        clipboard_count=int(NSPasteboard.generalPasteboard().changeCount()),  # counter only, never contents
    )


class ChromeProbe:
    """Asks Chrome for the front tab's URL + whether the window is incognito.

    Needs Automation → Google Chrome. Only called while Chrome is frontmost (so
    it never launches Chrome). The URL is reduced to domain+type by the caller
    and never stored.
    """

    def __init__(self):
        self._script = NSAppleScript.alloc().initWithSource_(_CHROME_SCRIPT)
        self.last_error: Optional[str] = None

    def front_tab(self) -> Optional[tuple[bool, str]]:
        result, err = self._script.executeAndReturnError_(None)
        if err is not None:
            self.last_error = str(err.get("NSAppleScriptErrorMessage", err))
            return None
        self.last_error = None
        text = result.stringValue() or ""
        if not text:
            return None
        mode, _, url = text.partition("\n")
        return mode.strip() == "incognito", url.strip()


def screen_locked() -> bool:
    """Locked screen or screensaver: nobody is working, and nothing should be probed."""
    from Quartz import CGSessionCopyCurrentDictionary
    d = CGSessionCopyCurrentDictionary() or {}
    return bool(d.get("CGSSessionScreenIsLocked", False))


def accessibility_trusted() -> bool:
    from ApplicationServices import AXIsProcessTrusted
    return bool(AXIsProcessTrusted())


def focused_window_title(pid: int) -> Optional[str]:
    """Title of the focused window of `pid`. Needs Accessibility; None without it."""
    from ApplicationServices import (AXUIElementCopyAttributeValue, AXUIElementCreateApplication,
                                     kAXFocusedWindowAttribute, kAXTitleAttribute)
    if not accessibility_trusted():
        return None
    from ApplicationServices import AXUIElementSetMessagingTimeout
    app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, AX_TIMEOUT_S)
    err, win = AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute, None)
    if err or win is None:
        return None
    err, title = AXUIElementCopyAttributeValue(win, kAXTitleAttribute, None)
    return str(title) if not err and title else None


def request_accessibility_prompt() -> bool:
    """Show macOS's own 'allow Accessibility' prompt (only when the user asks to enable titles)."""
    from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
    return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True}))


# ---- Phase B: clicks + app categories -------------------------------------

class ClickCounter:
    """Counts mouse clicks system-wide: a number only. No position, no target, no keys.

    Uses an NSEvent *global monitor* for mouse-down events, which macOS allows
    without Accessibility or Input Monitoring (only key monitoring needs those).
    Needs a running main run loop (menu-bar app, or `helm session` pumping it).
    """

    def __init__(self):
        from AppKit import NSEvent, NSEventMaskLeftMouseDown, NSEventMaskRightMouseDown
        self.count = 0
        self._monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            NSEventMaskLeftMouseDown | NSEventMaskRightMouseDown, self._on_click)

    def _on_click(self, _event) -> None:
        self.count += 1  # the event object is dropped immediately; nothing else is read

    def take(self) -> int:
        n, self.count = self.count, 0
        return n

    def close(self) -> None:
        if self._monitor is not None:
            from AppKit import NSEvent
            NSEvent.removeMonitor_(self._monitor)
            self._monitor = None


# Friendly categories. Apple's LSApplicationCategoryType is vendor-chosen and
# sometimes missing (Chrome) or odd (Wispr Flow says developer-tools).
CATEGORY_OVERRIDES = {
    "com.google.Chrome": "browser", "com.apple.Safari": "browser", "org.mozilla.firefox": "browser",
    "company.thebrowser.Browser": "browser", "com.microsoft.edgemac": "browser", "com.brave.Browser": "browser",
    "com.electron.wispr-flow": "dictation", "com.apple.mail": "email", "com.microsoft.Outlook": "email",
    "com.tinyspeck.slackmacgap": "communication", "us.zoom.xos": "communication",
    "com.microsoft.teams2": "communication", "com.apple.iCal": "calendar",
    "com.microsoft.Excel": "spreadsheets", "com.apple.iWork.Numbers": "spreadsheets",
    "com.microsoft.Word": "documents", "com.apple.iWork.Pages": "documents",
    "com.microsoft.Powerpoint": "presentations", "com.apple.iWork.Keynote": "presentations",
    "com.apple.finder": "files", "com.apple.Preview": "documents", "com.adobe.Reader": "documents",
    "com.apple.Terminal": "developer-tools", "com.googlecode.iterm2": "developer-tools",
    "com.microsoft.VSCode": "developer-tools", "notion.id": "notes", "com.apple.Notes": "notes",
    "com.figma.Desktop": "design", "com.spotify.client": "music", "com.apple.Music": "music",
    "com.quickbooks.mac": "finance", "com.intuit.QuickBooks": "finance",
}
_category_cache: dict[str, str] = {}


def app_category(bundle_id: str | None, pid: int | None) -> str | None:
    if not bundle_id:
        return None
    if bundle_id in CATEGORY_OVERRIDES:
        return CATEGORY_OVERRIDES[bundle_id]
    if bundle_id in _category_cache:
        return _category_cache[bundle_id]
    cat = None
    try:
        from AppKit import NSBundle, NSRunningApplication
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid) if pid else None
        url = app.bundleURL() if app else None
        info = NSBundle.bundleWithURL_(url).infoDictionary() if url else None
        raw = (info or {}).get("LSApplicationCategoryType")
        if raw:
            cat = str(raw).replace("public.app-category.", "")
    except Exception:
        cat = None
    _category_cache[bundle_id] = cat or "other"
    return _category_cache[bundle_id]
