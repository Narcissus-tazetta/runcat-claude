#!/bin/sh
# Stops and removes the RunCat Neo "Claude Usage" custom metrics source installed by install.sh.
set -eu

LABEL="local.runcat-claude.oauth-usage"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT_DST="$HOME/.claude/runcat-oauth-usage.py"

# Recover the snapshot path from the installed plist so a RUNCAT_OUT_FILE override is removed
# too, rather than leaving it behind while deleting a default-path file that was never written.
# The -f guard matters: on a missing file PlistBuddy prints "File Doesn't Exist, Will Create:"
# to stdout and still exits 0, which would otherwise be captured as the path to delete.
OUT_FILE=""
if [ -f "$PLIST_DST" ]; then
  OUT_FILE="$(/usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:RUNCAT_OUT_FILE" "$PLIST_DST" 2>/dev/null || true)"
fi
if [ -z "$OUT_FILE" ]; then
  OUT_FILE="${RUNCAT_OUT_FILE:-$HOME/.claude/runcat-oauth-usage.json}"
fi

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
rm -f "$PLIST_DST" "$SCRIPT_DST" "$OUT_FILE"

echo "Uninstalled. Remove the source from RunCat Neo's Settings -> Metrics -> Custom Metrics if it's still listed there."
