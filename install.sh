#!/bin/sh
# Installs the RunCat Neo "Claude Usage" custom metrics source:
#   1. copies runcat-oauth-usage.py to ~/.claude/
#   2. copies the launchd plist to ~/Library/LaunchAgents/, patched with your home path
#   3. bootstraps the LaunchAgent so it starts running every few minutes
#
# RUNCAT_OUT_FILE and RUNCAT_NO_KEYCHAIN_WRITE are read from the environment and baked into
# the installed plist, so the scheduled agent behaves the same as this one-off verification
# run. See README.md.
#
# Safe to re-run: it bootouts any existing copy of the agent first.
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="local.runcat-claude.oauth-usage"
PLIST_SRC="$SCRIPT_DIR/$LABEL.plist"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT_DST="$HOME/.claude/runcat-oauth-usage.py"
# Must mirror the default in runcat-oauth-usage.py.
OUT_FILE="${RUNCAT_OUT_FILE:-$HOME/.claude/runcat-oauth-usage.json}"

if [ "$(uname)" != "Darwin" ]; then
  echo "install.sh: this sample reads the macOS Keychain, so it only runs on macOS." >&2
  exit 1
fi

# PlistBuddy re-serializes the file, dropping the explanatory XML comments, so only reach for
# it when there is actually an override to bake in.
plist_set_env() {
  /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$PLIST_DST" >/dev/null 2>&1 || true
  /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:$1 string $2" "$PLIST_DST" >/dev/null 2>&1 ||
    /usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:$1 $2" "$PLIST_DST"
}

mkdir -p "$HOME/.claude" "$HOME/Library/LaunchAgents" "$(dirname "$OUT_FILE")" "$HOME/Library/Logs"
cp "$SCRIPT_DIR/runcat-oauth-usage.py" "$SCRIPT_DST"
chmod +x "$SCRIPT_DST"

sed "s#/Users/YOU#$HOME#g" "$PLIST_SRC" > "$PLIST_DST"
if [ -n "${RUNCAT_OUT_FILE:-}" ]; then
  plist_set_env RUNCAT_OUT_FILE "$RUNCAT_OUT_FILE"
fi
if [ -n "${RUNCAT_NO_KEYCHAIN_WRITE:-}" ]; then
  plist_set_env RUNCAT_NO_KEYCHAIN_WRITE "$RUNCAT_NO_KEYCHAIN_WRITE"
fi

echo "Running once by hand to verify it works..."
if /usr/bin/python3 "$SCRIPT_DST"; then
  echo "OK — wrote $OUT_FILE"
  cat "$OUT_FILE"
  echo
else
  echo "The script failed on its first run (see the message above)." >&2
  echo "Common cause: not signed in yet. Run 'claude' once to authenticate, then re-run install.sh." >&2
  exit 1
fi

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_DST"

echo
echo "Installed. The agent will refresh $OUT_FILE every 3 minutes."
echo "Next: in RunCat Neo, go to Settings -> Metrics -> Custom Metrics -> Add Custom Metrics Source,"
echo "and choose $OUT_FILE"
