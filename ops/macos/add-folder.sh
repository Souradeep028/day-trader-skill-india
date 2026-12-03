#!/usr/bin/env bash
# Run another paper account beside ~/trading: its own trading folder ~/trading-NAME (its own budget, limits,
# watchlist and forward test), on the same pinned code, the same Mac and the same Kite login.
#   ops/macos/add-folder.sh NAME              # link the Kite login in, fill in and (re)load its two agents
#   ops/macos/add-folder.sh NAME --dry-run    # only print what it would do
#   ops/macos/add-folder.sh NAME --remove     # unload its agents (the folder and its records stay)
# The folder needs trader/config.json and trader/forward.json first (scheduler.py setup, then forward.py start). In
# its config: "watchlist" (its list file), "pass_every_min" 10 and a "pass_offset_min" and "evening_offset_min" of
# its own, so the folders take turns with Kite's request budget (kitedata paces them all through one file too).
# Agents: com.daytrader.scheduler.NAME (the day) and com.daytrader.settle.NAME (legs a sleeping Mac left open).
# The session guard (com.daytrader.awake) keeps the Mac awake for every folder; its pass counts are ~/trading's.
set -euo pipefail
NAME=${1:?usage: add-folder.sh NAME [--dry-run|--remove]}
MODE=${2:-}
[[ "$NAME" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "NAME: lower-case letters, digits and dashes"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
FOLDER="$HOME/trading-$NAME"
DEST="$HOME/trading/launchd"
LA="$HOME/Library/LaunchAgents"
PY=${PYTHON:-$(command -v python3)}
run() { if [ "$MODE" = "--dry-run" ]; then echo "+ $*"; else "$@"; fi; }
labels="com.daytrader.scheduler.$NAME com.daytrader.settle.$NAME"
if [ "$MODE" = "--remove" ]; then
  for label in $labels; do launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true; rm -f "$LA/$label.plist"; done
  echo "unloaded $labels; $FOLDER is kept"
  exit 0
fi
for f in trader/config.json trader/forward.json; do
  [ -f "$FOLDER/$f" ] || { echo "no $FOLDER/$f: scheduler.py setup and forward.py start there first"; exit 1; }
done
[ -f "$HOME/trading/trader/state/kite_session.json" ] || { echo "no Kite login in ~/trading (kite_setup.py)"; exit 1; }
run mkdir -p "$FOLDER/trader/state" "$FOLDER/trader/logs" "$DEST" "$LA"
# one login: kite_setup.py in ~/trading renews it for all (each folder keeps its own instrument list, refreshed daily)
run ln -sfn "$HOME/trading/trader/state/kite_session.json" "$FOLDER/trader/state/kite_session.json"
for kind in scheduler settle; do
  label="com.daytrader.$kind.$NAME"
  out="$DEST/$label.plist"
  if [ "$MODE" = "--dry-run" ]; then
    echo "+ fill $HERE/com.daytrader.$kind.folder.plist -> $out, $LA/$label.plist (FOLDER=$FOLDER)"
  else
    sed -e "s|__HOME__|$HOME|g" -e "s|__PYTHON__|$PY|g" -e "s|__FOLDER__|$FOLDER|g" -e "s|__NAME__|$NAME|g" \
      "$HERE/com.daytrader.$kind.folder.plist" > "$out"
    plutil -lint "$out" >/dev/null
    cp "$out" "$LA/$label.plist"
  fi
  run launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  run launchctl bootstrap "gui/$(id -u)" "$LA/$label.plist"
done
[ "$MODE" = "--dry-run" ] || launchctl list | grep "daytrader.*$NAME"
