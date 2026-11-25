#!/bin/zsh
# HELM installer. Run from the folder you cloned:   ./install.sh
#
# What it does (nothing system-wide, no sudo):
#   1. checks this is a Mac with macOS 13+
#   2. makes sure `uv` (Python package manager) is available
#   3. creates .venv/ in this folder with Python 3.13 and installs HELM into it
#   4. builds Helm.app (runs this folder's code) and copies it to ~/Applications
#   5. optionally saves your Anthropic API key to ~/helm/.env (owner-only)
#   6. opens HELM
# Undo all of it with ./uninstall.sh.
set -euo pipefail
cd "$(dirname "$0")"
REPO="$(pwd)"
HELM_HOME="${HELM_HOME:-$HOME/helm}"
APPS="${HELM_APPS_DIR:-$HOME/Applications}"
NO_OPEN="${HELM_NO_OPEN:-}"

bold() { print -P "%B$1%b"; }
step() { print -P "\n%F{208}▸%f %B$1%b"; }
die()  { print -P "%F{red}✕%f $1"; exit 1; }

bold "HELM installer"
echo "Installs into: $REPO/.venv  ·  app: $APPS/Helm.app  ·  your data: $HELM_HOME/data"

# 1 ── macOS only ---------------------------------------------------------------------------
step "Checking your Mac"
[[ "$(uname -s)" == "Darwin" ]] || die "HELM only runs on macOS."
MAJOR="$(sw_vers -productVersion | cut -d. -f1)"
(( MAJOR >= 13 )) || die "HELM needs macOS 13 (Ventura) or newer; this Mac has $(sw_vers -productVersion)."
echo "macOS $(sw_vers -productVersion) on $(uname -m)  ✓"

# 2 ── uv ----------------------------------------------------------------------------------
step "Checking for uv (installs Python packages)"
if ! command -v uv >/dev/null 2>&1; then
  [[ -x "$HOME/.local/bin/uv" ]] && export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    read -q "REPLY?uv isn't installed. Install it with Homebrew (brew install uv)? [y/N] " || die "HELM needs uv. Install it from https://docs.astral.sh/uv/ and run ./install.sh again."
    echo; brew install uv
  else
    die "HELM needs uv. Install it (see https://docs.astral.sh/uv/getting-started/installation/), then run ./install.sh again."
  fi
fi
echo "$(uv --version)  ✓"

# 3 ── Python env + HELM ---------------------------------------------------------------------
step "Installing HELM into .venv (first time takes a minute or two)"
if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c 'import sys; assert sys.version_info[:2] == (3, 13)' 2>/dev/null; then
  rm -rf .venv
  uv venv --python 3.13 .venv   # uv downloads Python 3.13 if you don't have it
fi
uv pip install --python .venv/bin/python -q -e ".[app]"
.venv/bin/python -c "import helm, rumps, WebKit" || die "Install finished but HELM can't start. Please open an issue with the output above."
echo "HELM $(.venv/bin/python -c 'import importlib.metadata as m; print(m.version("helm"))')  ✓"

# 4 ── the app -------------------------------------------------------------------------------
step "Building Helm.app"
packaging/build_app.sh
mkdir -p "$APPS"
if [[ -d "$APPS/Helm.app" ]]; then   # updating: quit the running copy first
  osascript -e 'tell application "Helm" to quit' >/dev/null 2>&1 || true
  sleep 1
  rm -rf "$APPS/Helm.app"
fi
ditto packaging/dist/Helm.app "$APPS/Helm.app"
echo "Installed $APPS/Helm.app  ✓  (find it in Spotlight: “Helm”)"

# 5 ── Claude (optional) -----------------------------------------------------------------------
step "Connect Claude (optional, you can do this in the app instead)"
mkdir -p "$HELM_HOME"
if grep -qs '^ANTHROPIC_API_KEY=' "$HELM_HOME/.env"; then
  echo "An API key is already saved in $HELM_HOME/.env  ✓"
elif [[ -t 0 ]]; then
  echo "HELM uses Claude to design automations. Get a key at https://console.anthropic.com/settings/keys"
  echo -n "Paste your Anthropic API key (or press Return to skip): "
  read -rs KEY; echo
  if [[ -n "$KEY" ]]; then
    HELM_HOME="$HELM_HOME" .venv/bin/python -c 'import os,sys; from pathlib import Path; from helm import credentials as c
try:
    c.save(Path(os.environ["HELM_HOME"]), sys.stdin.read().strip()); print("Saved (only on this Mac)  ✓")
except ValueError as e:
    print(f"Not saved: {e} You can add it in the app later.")' <<< "$KEY"
  else
    echo "Skipped. Add it later in HELM → Privacy & settings → Claude."
  fi
  unset KEY
fi

# 6 ── go ------------------------------------------------------------------------------------
step "Done"
cat <<EOF
HELM lives in your menu bar (○ Helm). The first time it opens you'll get a short welcome.
macOS will ask for a few permissions as you use it. Everything is explained in the app,
and docs/permissions.md lists each one and why.

  Update later:   git pull && ./install.sh
  Remove:         ./uninstall.sh
EOF
[[ -z "$NO_OPEN" ]] && open "$APPS/Helm.app"
exit 0
