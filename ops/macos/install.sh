#!/usr/bin/env bash
# Install the day-trader run's macOS LaunchAgents for this user, from the templates beside this file.
#   ops/macos/install.sh                    # copy the scripts to ~/trading/launchd, fill in the plists, (re)load all
#   ops/macos/install.sh --dry-run          # only print what it would do
# The scheduler runs the PINNED copy of the code (~/day-trader-run), never this checkout. Phone alerts: put an
# ntfy.sh topic only you know in ~/trading/launchd/.ntfy-topic (chmod 600); without it alerts stay on the Mac.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DEST="$HOME/trading/launchd"
LA="$HOME/Library/LaunchAgents"
PY=${PYTHON:-$(command -v python3)}
DRY=${1:-}
run() { if [ "$DRY" = "--dry-run" ]; then echo "+ $*"; else "$@"; fi; }
[ -d "$HOME/trading/trader" ] || { echo "no ~/trading/trader: run 'python3 core/trader.py setup' in ~/trading first"; exit 1; }
[ -d "$HOME/day-trader-run" ] || { echo "no ~/day-trader-run: pin a copy of the code there first (see the README)"; exit 1; }
run mkdir -p "$DEST" "$LA" "$HOME/trading/trader/logs"
for f in session-guard.py notify-relay.py settle-missed.py backup-trading.py shadow-lists.py; do run cp "$HERE/$f" "$DEST/$f"; done
for name in notify scheduler awake settle backup shadowlists; do
  label="com.daytrader.$name"
  src="$HERE/$label.plist"
  out="$DEST/$label.plist"
  if [ "$DRY" = "--dry-run" ]; then
    echo "+ fill $src -> $out, $LA/$label.plist (HOME=$HOME, PYTHON=$PY)"
  else
    sed -e "s|__HOME__|$HOME|g" -e "s|__PYTHON__|$PY|g" "$src" > "$out"
    plutil -lint "$out" >/dev/null
    cp "$out" "$LA/$label.plist"
  fi
  run launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  run launchctl bootstrap "gui/$(id -u)" "$LA/$label.plist"
done
[ "$DRY" = "--dry-run" ] || launchctl list | grep daytrader
