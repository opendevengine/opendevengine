#!/usr/bin/env bash
# Send a one-line message to an agent pane in the opendevengine-agents tmux session.
# Adapted from the TrainLM multi-agent workspace.
#   scripts/agent_send.sh <lead|codex|opencode|claude-local> <text...>
#   scripts/agent_send.sh <worker> --task T-007     standard task dispatch line
#   scripts/agent_send.sh owner <text...>           tmux message + bell, no typing
# Panes are found by their @agent option (title first word as fallback). Never types into window 2 (control).
set -euo pipefail

SESSION=${OPENDEVENGINE_SESSION:-opendevengine-agents}
BOARD=${OPENDEVENGINE_BOARD:-$HOME/ai/projects/opendevengine-agents/board}
FROM=${OPENDEVENGINE_AGENT:-unknown}

usage() { sed -n '4,8p' "$0" >&2; exit 2; }
[ $# -ge 2 ] || usage
to=$1; shift
case "$to" in lead|codex|opencode|claude-local|owner) ;; *) echo "unknown agent: $to" >&2; usage ;; esac

if [ "${1:-}" = "--task" ]; then
  id=${2:-}
  [[ "$id" =~ ^T-[0-9]{3,}$ ]] || { echo "bad task id: $id" >&2; exit 2; }
  [ -f "$BOARD/$id.md" ] || { echo "missing $BOARD/$id.md" >&2; exit 1; }
  msg="[from $FROM] Task $id. If not yet read this session, read agents/prompts/$to.md. Then do $BOARD/$id.md and finish as your prompt says."
else
  msg="[from $FROM] $*"
fi
msg=${msg//$'\n'/ }

mkdir -p "$BOARD"
printf '%s %s -> %s: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$FROM" "$to" "$msg" >>"$BOARD/.dispatch.log"

TAB=$'\t'
find_pane() {  # $1 = agent name; prints pane id of window 'agents'
  # A pane whose @agent option equals the name wins. Only untagged panes may
  # match by the first word of their title (sessions started before tagging).
  tmux list-panes -t "$SESSION:agents" -F "#{pane_id}${TAB}#{@agent}${TAB}#{pane_title}" 2>/dev/null \
    | awk -F "$TAB" -v n="$1" '
        $2 == n { print $1; found = 1; exit }
        $2 == "" && !fb { split($3, w, " "); if (w[1] == n) fb = $1 }
        END { if (!found && fb) print fb }'
}

if [ "$to" = owner ]; then
  tmux display-message -t "$SESSION" -d 15000 "OWNER NEEDED: $msg" 2>/dev/null || true
  lead=$(find_pane lead || true)
  if [ -n "$lead" ]; then
    tty=$(tmux display-message -p -t "$lead" '#{pane_tty}')
    printf '\a' >"$tty" 2>/dev/null || true
  fi
  echo "owner notified"
  exit 0
fi

pane=$(find_pane "$to")
[ -n "$pane" ] || { echo "no pane titled '$to' in $SESSION:agents" >&2; exit 1; }
tmux send-keys -t "$pane" -l -- "$msg"
sleep 0.5
tmux send-keys -t "$pane" Enter
echo "sent to $to"
