#!/usr/bin/env bash
# Nudge the lead about stale tasks, so the autonomous loop cannot stall silently.
# Adapted from the TrainLM multi-agent workspace.
# A task is stale when its file says 'status: assigned', it has no result file,
# and it is older than OPENDEVENGINE_STALE_MIN minutes. Each stale task is nudged at
# most once per OPENDEVENGINE_STALE_MIN. Costs no tokens unless a task is stale.
#   scripts/agent_watchdog.sh          loop forever (run in tmux window 1)
#   scripts/agent_watchdog.sh --once   one check, then exit
set -uo pipefail

BOARD=${OPENDEVENGINE_BOARD:-$HOME/ai/projects/opendevengine-agents/board}
STALE_MIN=${OPENDEVENGINE_STALE_MIN:-45}
INTERVAL=${OPENDEVENGINE_WATCHDOG_SEC:-300}
HERE=$(cd "$(dirname "$0")" && pwd)

check() {
  [ -d "$BOARD" ] || return 0
  local f id marker
  for f in "$BOARD"/T-*.md; do
    [ -e "$f" ] || continue
    case "$f" in *.result.md) continue ;; esac
    id=$(basename "$f" .md)
    grep -qE '^status:[[:space:]]*assigned' "$f" || continue
    [ -e "$BOARD/$id.result.md" ] && continue
    [ -n "$(find "$f" -mmin +"$STALE_MIN" 2>/dev/null)" ] || continue
    marker="$BOARD/.nudged-$id"
    if [ -e "$marker" ] && [ -z "$(find "$marker" -mmin +"$STALE_MIN" 2>/dev/null)" ]; then
      continue
    fi
    touch "$marker"
    OPENDEVENGINE_AGENT=watchdog "$HERE/agent_send.sh" lead \
      "$id still assigned after ${STALE_MIN}m with no result. Check that worker's pane." >/dev/null 2>&1 \
      && echo "$(date -u +%H:%M) nudged lead: $id"
  done
}

if [ "${1:-}" = "--once" ]; then check; exit 0; fi
echo "watchdog: board=$BOARD stale=${STALE_MIN}m every ${INTERVAL}s"
while true; do check; sleep "$INTERVAL"; done
