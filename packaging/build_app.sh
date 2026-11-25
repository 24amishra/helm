#!/bin/zsh
# Builds dist/Helm.app in py2app *alias* mode: the app runs this repo's code in
# place (edits take effect on relaunch), but macOS sees a real app named Helm,
# so Accessibility / Automation / Files permissions belong to Helm, not Terminal.
# This script installs nothing: the app lives in packaging/dist/ (install.sh copies it
# to ~/Applications).
set -euo pipefail
cd "$(dirname "$0")"
rm -rf build dist
../.venv/bin/python setup_app.py py2app -A >/dev/null
codesign --force --deep --sign - dist/Helm.app   # ad-hoc signature so TCC can remember grants
echo "built $(pwd)/dist/Helm.app"
