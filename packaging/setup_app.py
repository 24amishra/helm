"""py2app config for Helm.app. Build with packaging/build_app.sh, not directly."""
from setuptools import setup

PLIST = {
    "CFBundleName": "Helm",
    "CFBundleDisplayName": "Helm",
    "CFBundleIdentifier": "local.helm.agent",
    "CFBundleShortVersionString": "0.1.0",
    "LSUIElement": True,  # menu-bar only, no Dock icon
    # Shown by macOS in the permission prompts:
    "NSAppleEventsUsageDescription":
        "Helm asks Chrome for the current tab's domain and whether the window is Incognito "
        "(so it can pause). It never reads page content or full URLs.",
    "NSDesktopFolderUsageDescription": "Helm notices files being created or moved (names are never stored).",
    "NSDocumentsFolderUsageDescription": "Helm notices files being created or moved (names are never stored).",
    "NSDownloadsFolderUsageDescription": "Helm notices downloads and where you move them (names are never stored).",
}

setup(
    name="Helm",
    app=["app_main.py"],
    options={"py2app": {"plist": PLIST, "packages": ["helm"]}},
)
