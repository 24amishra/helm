#!/bin/zsh
# Removes HELM: the app, this folder's .venv and build, and (if you say so) everything
# HELM recorded. It never deletes this folder itself or files your automations moved.
set -euo pipefail
cd "$(dirname "$0")"
HELM_HOME="${HELM_HOME:-$HOME/helm}"
APPS="${HELM_APPS_DIR:-$HOME/Applications}"

print -P "%BUninstall HELM%b"
cat <<EOF

Before you go: automations keep what they did (filed files stay filed, reminders and
calendar blocks stay). To reverse them, open HELM → My automations → "Undo everything"
on each one first.

EOF
read -q "REPLY?Continue uninstalling? [y/N] " || { echo; echo "Cancelled."; exit 0; }
echo

osascript -e 'tell application "Helm" to quit' >/dev/null 2>&1 || true
sleep 1
rm -rf "$APPS/Helm.app" packaging/dist packaging/build .venv
echo "Removed the app and its Python environment  ✓"

echo
read -q "REPLY?Also delete everything HELM recorded and learned (sessions, recommendations, memory, your API key)? [y/N] " && {
  echo
  rm -rf "$HELM_HOME/data" "$HELM_HOME/techniques"
  rm -f "$HELM_HOME/.env" "$HELM_HOME/profile.yaml" "$HELM_HOME/config.yaml" "$HELM_HOME/never_watch.yaml" \
        "$HELM_HOME/system_profile.json" "$HELM_HOME/onboarding.json"
  rmdir "$HELM_HOME" 2>/dev/null || true   # only if now empty (never removes a cloned repo)
  echo "Deleted HELM's data  ✓"
} || echo "\nKept your data in $HELM_HOME (delete it any time)."

cat <<EOF

Done. macOS may still list HELM under System Settings → Privacy & Security; you can
remove it there. If HELM added terminal aliases, ~/.helm_aliases.zsh can be deleted.
EOF
