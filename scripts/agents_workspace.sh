#!/usr/bin/env bash
# Create (or reuse) the OpenDevEngine development-agent tmux session with 3 windows.
# Adapted from the TrainLM multi-agent workspace launcher (with AgentFoundry fixes).
# These agents build OpenDevEngine; they are not the runtime agents the app launches.
#   0 agents   4 agent panes (see agents/PROTOCOL.md):
#                lead          Claude Code, main checkout on main; drives the project
#                codex         Codex CLI, worktree agent/codex
#                opencode      opencode on a local Ollama model, worktree agent/opencode
#                claude-local  Claude Code on a local Ollama model, worktree agent/claude-local
#   1 monitor  nvtop (GPU), btop (CPU/RAM/disk), agent watchdog
#   2 control  owner shell in the main checkout (gates: pushes, live provider runs)
#
# Run on ryzen-ai. View from iTerm2 on the MacBook with native panes:
#   ssh -t <user>@<host> 'bash ~/ai/projects/opendevengine/scripts/agents_workspace.sh --attach-cc'
#
# Agents run with permission prompts BYPASSED (owner choice). Safety net:
# scripts/agent_guard.py runs before every tool call (Claude: .claude/settings.json,
# Codex: .codex/hooks.json, opencode: .opencode/plugin/agent-guard.js). The guard also
# needs the untracked protected-project list; without it no agent is started.
#
# Env (all optional):
#   OPENCODE_MODEL / CLAUDE_LOCAL_MODEL  local models, already pulled (default qwen3:8b);
#                  CLAUDE_LOCAL_MODEL=off leaves the claude-local pane as an idle shell
#   LEAD_ARGS      extra args for the lead's claude   (default "--effort medium")
#   CODEX_ARGS     extra args for codex               (default "-c model_reasoning_effort=medium")
#   OPENDEVENGINE_REPO       main checkout   (default ~/ai/projects/opendevengine)
#   OPENDEVENGINE_WORKTREES  worktree root   (default ~/ai/projects/opendevengine-agents)
#   OPENDEVENGINE_BOARD      task board      (default $OPENDEVENGINE_WORKTREES/board)
#   OPENDEVENGINE_BASE       base branch     (default main)
#   OPENDEVENGINE_PROTECTED_FILE  protected-project list (default $OPENDEVENGINE_WORKTREES/protected-projects.txt)
#   OPENDEVENGINE_DEV_PYTHON      interpreter for tests (default $OPENDEVENGINE_REPO/.venv/bin/python)
#   OPENDEVENGINE_SESSION    tmux session    (default opendevengine-agents)
#   OLLAMA_URL         Ollama endpoint (default: from OLLAMA_HOST, else http://localhost:11434)
#
# Flags: --attach-cc (iTerm2 control mode), --attach (plain tmux), --no-start
#        (open panes, do not start agents), --dry-run (print, change nothing).
#
# Never stops processes, never pulls models, never touches the GPU itself.
# Local models DO use VRAM on the shared GPU; see agents/PROTOCOL.md (Resources).
set -euo pipefail

REPO=${OPENDEVENGINE_REPO:-$HOME/ai/projects/opendevengine}
WT_ROOT=${OPENDEVENGINE_WORKTREES:-$HOME/ai/projects/opendevengine-agents}
BOARD=${OPENDEVENGINE_BOARD:-$WT_ROOT/board}
BASE=${OPENDEVENGINE_BASE:-main}
SESSION=${OPENDEVENGINE_SESSION:-opendevengine-agents}
PROTECTED_FILE=${OPENDEVENGINE_PROTECTED_FILE:-$WT_ROOT/protected-projects.txt}
DEV_PYTHON=${OPENDEVENGINE_DEV_PYTHON:-$REPO/.venv/bin/python}
# Ollama may listen on a single non-loopback address (for example a Tailscale
# IP). If OLLAMA_URL is unset and localhost does not answer, use the address
# Ollama listens on. Query only; Ollama itself is never touched.
if [ -z "${OLLAMA_URL:-}" ] && [ -n "${OLLAMA_HOST:-}" ]; then
  # Same endpoint the ollama CLI uses; a bare [IPv6] address has colons but no port.
  OLLAMA_URL=$OLLAMA_HOST
  case "$OLLAMA_URL" in http://*|https://*) ;; *) OLLAMA_URL="http://$OLLAMA_URL" ;; esac
  hostport=${OLLAMA_URL#*://}
  if [[ "$hostport" == \[*\] || "$hostport" != *:* ]]; then OLLAMA_URL="$OLLAMA_URL:11434"; fi
fi
if [ -z "${OLLAMA_URL:-}" ]; then
  OLLAMA_URL=http://localhost:11434
  if ! curl -s -m 3 -o /dev/null "$OLLAMA_URL/api/tags" 2>/dev/null; then
    addr=$(ss -ltnH 2>/dev/null | awk '$4 ~ /:11434$/ {print $4; exit}')
    case "$addr" in
      ""|"*:11434"|"0.0.0.0:11434"|"[::]:11434") ;;
      *) OLLAMA_URL="http://$addr" ;;
    esac
  fi
fi
OPENCODE_MODEL=${OPENCODE_MODEL:-qwen3:8b}
CLAUDE_LOCAL_MODEL=${CLAUDE_LOCAL_MODEL:-qwen3:8b}
LEAD_ARGS=${LEAD_ARGS:---effort medium}
CODEX_ARGS=${CODEX_ARGS:--c model_reasoning_effort=medium}

ATTACH="" DRY=0 START=1
for arg in "$@"; do
  case "$arg" in
    --attach-cc) ATTACH=cc ;;
    --attach) ATTACH=plain ;;
    --dry-run) DRY=1 ;;
    --no-start) START=0 ;;
    -h|--help) sed -n '2,38p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

warn() { echo "WARN: $*" >&2; }
die() { echo "ERROR: $*" >&2; exit 1; }
run() { if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi; }

attach() {
  [ "$DRY" = 1 ] && { echo "+ attach ($ATTACH) $SESSION"; return; }
  case "$ATTACH" in
    cc) exec tmux -CC attach -t "$SESSION" ;;
    plain) exec tmux attach -t "$SESSION" ;;
  esac
}

command -v tmux >/dev/null || die "tmux not installed"
command -v git >/dev/null || die "git not installed"
command -v python3 >/dev/null || die "python3 not installed (needed by the guard hook)"

# Reuse a running session: never kill or rebuild it (agents may be mid-task).
# --dry-run still prints the full plan (pane commands included), changing nothing.
if tmux has-session -t "=$SESSION" 2>/dev/null && [ "$DRY" = 1 ]; then
  echo "session '$SESSION' already running; a real run would reuse it unchanged."
  echo "Printing what a fresh launch would do:"
elif tmux has-session -t "=$SESSION" 2>/dev/null; then
  echo "session '$SESSION' already running; reusing it"
  # Tag untagged agent panes (sessions started before @agent existed), by pane order.
  i=0
  for pane in $(tmux list-panes -t "$SESSION:agents" -F '#{pane_id}' 2>/dev/null); do
    names=(lead codex opencode claude-local)
    [ "$i" -lt 4 ] || break
    [ -n "$(tmux show-options -p -v -t "$pane" @agent 2>/dev/null)" ] || tmux set-option -p -t "$pane" @agent "${names[$i]}"
    i=$((i + 1))
  done
  echo "(to apply launcher changes: quit the agents, 'tmux kill-session -t $SESSION', run again)"
  attach
  exit 0
fi

for m in "$OPENCODE_MODEL" "$CLAUDE_LOCAL_MODEL"; do
  [ "$m" = off ] && continue
  [[ "$m" =~ ^[A-Za-z0-9._:/-]+$ ]] || die "invalid model name: $m"
done
git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1 || die "not a git repo: $REPO"
git -C "$REPO" show-ref --verify --quiet "refs/heads/$BASE" || die "base branch '$BASE' missing in $REPO"
[ -f "$REPO/scripts/agent_guard.py" ] || die "guard missing in $REPO (git pull first)"
# The guard fails closed for workspace agents without the protected-project list.
# Check it here so no agent starts with a guard that cannot initialize.
[ -s "$PROTECTED_FILE" ] || die "protected-project list missing or empty: $PROTECTED_FILE"
probe='{"tool_name":"Bash","tool_input":{"command":"git status"}}'
for a in lead codex opencode claude-local; do
  OPENDEVENGINE_AGENT=$a OPENDEVENGINE_PROTECTED_FILE=$PROTECTED_FILE OPENDEVENGINE_SESSION=$SESSION \
    python3 -I "$REPO/scripts/agent_guard.py" <<<"$probe" >/dev/null 2>&1 \
    || die "guard does not initialize for '$a' (run: python3 -I scripts/agent_guard.py with that env)"
done
[ -x "$DEV_PYTHON" ] || warn "test interpreter $DEV_PYTHON missing; create it: python3 -m venv .venv && .venv/bin/pip install -e '.[full]'"

for tool in claude codex opencode ollama; do
  command -v "$tool" >/dev/null || warn "'$tool' not on PATH; its pane will show the error"
done
if command -v ollama >/dev/null; then
  models=$(ollama list 2>/dev/null | awk 'NR>1 {print $1}') || models=""
  for m in "$OPENCODE_MODEL" "$CLAUDE_LOCAL_MODEL"; do
    [ "$m" = off ] && continue
    grep -qxF "$m" <<<"$models" || grep -qxF "$m:latest" <<<"$models" \
      || warn "model '$m' not in 'ollama list' (not pulling it; pull it yourself if wanted)"
  done
fi
if command -v nvidia-smi >/dev/null; then
  free=$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null | head -n1 || true)
  [ -n "$free" ] && echo "GPU free VRAM: ${free} MiB (local models will reduce this)"
fi

# One worktree + branch per worker. Existing worktrees are kept; a clean one is
# fast-forwarded to $BASE so it has the current protocol, prompts and guard.
ensure_worktree() {
  local name=$1 wt="$WT_ROOT/$1" br="agent/$1"
  if [ -d "$wt" ]; then
    git -C "$wt" rev-parse --git-dir >/dev/null 2>&1 || die "$wt exists but is not a worktree"
    if [ -z "$(git -C "$wt" status --porcelain)" ]; then
      run git -C "$wt" merge --ff-only -q "$BASE" || warn "$name: cannot fast-forward to $BASE (has own commits); agent will rebase"
    else
      warn "$name: worktree has uncommitted changes; not updating it"
    fi
  else
    run mkdir -p "$WT_ROOT"
    if git -C "$REPO" show-ref --verify --quiet "refs/heads/$br"; then
      run git -C "$REPO" worktree add "$wt" "$br"
    else
      run git -C "$REPO" worktree add -b "$br" "$wt" "$BASE"
    fi
  fi
}

WORKERS=(codex opencode claude-local)
for a in "${WORKERS[@]}"; do ensure_worktree "$a"; done
run mkdir -p "$BOARD"

# opencode config (script-owned, regenerated each launch, git-ignored): Ollama
# provider plus bash deny rules on top of the guard plugin.
OC_CFG="$WT_ROOT/opencode/opencode.json"
if [ "$DRY" = 1 ]; then echo "+ write $OC_CFG"; else
  cat >"$OC_CFG" <<EOF
{
  "\$schema": "https://opencode.ai/config.json",
  "provider": {
    "ollama": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Ollama (local)",
      "options": { "baseURL": "$OLLAMA_URL/v1" },
      "models": { "$OPENCODE_MODEL": { "name": "$OPENCODE_MODEL" } }
    }
  },
  "model": "ollama/$OPENCODE_MODEL",
  "permission": {
    "edit": "allow",
    "webfetch": "allow",
    "bash": {
      "*": "allow",
      "*_GPU_AUTHORIZED*": "deny",
      "*_ALLOW_SHARED_GPU*": "deny",
      "*OPENDEVENGINE_EVAL_API_KEY*": "deny",
      "*OPENDEVENGINE_DOCKER_TESTS*": "deny",
      "sudo *": "deny",
      "kill *": "deny",
      "pkill *": "deny",
      "killall *": "deny",
      "systemctl *": "deny",
      "ollama *": "deny",
      "git push*": "deny",
      "gh *": "deny",
      "docker *": "deny",
      "tmux kill-*": "deny",
      "codex *": "deny",
      "claude *": "deny",
      "*api.anthropic.com*": "deny",
      "*api.openai.com*": "deny",
      "*huggingface/token*": "deny"
    }
  }
}
EOF
  EXCLUDE="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)/info/exclude"
  grep -qxF "opencode.json" "$EXCLUDE" 2>/dev/null || echo "opencode.json" >>"$EXCLUDE"
fi

q() { printf '%q' "$1"; }
pane_env() {  # $1 = agent name
  echo "export OPENDEVENGINE_AGENT=$1 OPENDEVENGINE_BOARD=$(q "$BOARD") OPENDEVENGINE_SESSION=$(q "$SESSION") OPENDEVENGINE_WORKTREES=$(q "$WT_ROOT") OPENDEVENGINE_PROTECTED_FILE=$(q "$PROTECTED_FILE") OPENDEVENGINE_DEV_PYTHON=$(q "$DEV_PYTHON");"
}
CMD_LEAD="$(pane_env lead) claude --dangerously-skip-permissions $LEAD_ARGS 'Read agents/prompts/lead.md and follow it. Start now.'"
CMD_CODEX="$(pane_env codex) codex --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --enable hooks $CODEX_ARGS"
# Codex ignores the project .codex/hooks.json (the guard) unless the project is trusted in
# ~/.codex/config.toml. Never start codex unguarded; the owner adds the trust entry.
CODEX_CFG=${CODEX_HOME:-$HOME/.codex}/config.toml
if ! python3 -I -c 'import sys, tomllib; c = tomllib.load(open(sys.argv[1], "rb")); sys.exit(c.get("projects", {}).get(sys.argv[2], {}).get("trust_level") != "trusted")' "$CODEX_CFG" "$REPO" 2>/dev/null; then
  warn "codex: $REPO is not trusted in $CODEX_CFG, so its guard hook would not load; codex will NOT start"
  CMD_CODEX="echo 'codex not started: guard hook needs trust. Owner: add [projects.\"$REPO\"] trust_level = \"trusted\" to $CODEX_CFG, then run the codex command from scripts/agents_workspace.sh --dry-run'"
fi
CMD_OPENCODE="$(pane_env opencode) opencode"
# Claude Code -> Ollama's Anthropic-compatible API. Env is scoped to this pane only.
CMD_CLAUDE_LOCAL="$(pane_env claude-local) ANTHROPIC_BASE_URL=$(q "$OLLAMA_URL") ANTHROPIC_AUTH_TOKEN=ollama ANTHROPIC_API_KEY= claude --dangerously-skip-permissions --model $(q "$CLAUDE_LOCAL_MODEL")"
if [ "$CLAUDE_LOCAL_MODEL" = off ]; then
  CMD_CLAUDE_LOCAL="echo 'claude-local disabled (CLAUDE_LOCAL_MODEL=off); the lead sends it no tasks'"
fi
CMD_WATCHDOG="$(pane_env watchdog) scripts/agent_watchdog.sh"

if command -v nvtop >/dev/null; then CMD_GPU="nvtop"
elif command -v nvidia-smi >/dev/null; then CMD_GPU="watch -n 2 nvidia-smi"
else CMD_GPU="echo 'no nvtop/nvidia-smi on this host'"; fi
if command -v btop >/dev/null; then CMD_SYS="btop"
elif command -v htop >/dev/null; then CMD_SYS="htop"
else CMD_SYS="top"; fi

if [ "$DRY" = 1 ]; then
  echo "+ window 0 'agents':"
  echo "    lead          ($REPO): $CMD_LEAD"
  echo "    codex         ($WT_ROOT/codex): $CMD_CODEX"
  echo "    opencode      ($WT_ROOT/opencode): $CMD_OPENCODE"
  echo "    claude-local  ($WT_ROOT/claude-local): $CMD_CLAUDE_LOCAL"
  echo "+ window 1 'monitor': $CMD_GPU / $CMD_SYS / watchdog"
  echo "+ window 2 'control': shell in $REPO"
  echo "+ board: $BOARD; agents started: $START"
  attach
  exit 0
fi

p1=$(tmux new-session -d -P -F '#{pane_id}' -s "$SESSION" -n agents -c "$REPO")
# Pin window numbers to 0/1/2 even if the user's tmux.conf sets base-index 1.
tmux set-option -t "$SESSION" base-index 0
[ "$(tmux display-message -p -t "$p1" '#{window_index}')" = 0 ] \
  || tmux move-window -s "$SESSION:agents" -t "$SESSION:0"
# Split in index order so 'tiled' gives: top = lead | codex, bottom = opencode | claude-local.
p2=$(tmux split-window -P -F '#{pane_id}' -t "$p1" -c "$WT_ROOT/codex")
p3=$(tmux split-window -P -F '#{pane_id}' -t "$p2" -c "$WT_ROOT/opencode")
p4=$(tmux split-window -P -F '#{pane_id}' -t "$p3" -c "$WT_ROOT/claude-local")
tmux select-layout -t "$SESSION:agents" tiled >/dev/null

tmux set-option -w -t "$SESSION:agents" pane-border-status top
tmux set-option -w -t "$SESSION:agents" pane-border-format ' #{pane_title} '
tmux set-option -t "$SESSION" history-limit 50000
# scripts/agent_send.sh finds panes by the @agent pane option. Agents can
# overwrite pane titles (Claude Code and codex set their own), so titles are
# only a fallback and a label.
agents=(lead codex opencode claude-local)
titles=("lead [$BASE]" "codex [agent/codex]" "opencode [agent/opencode]" "claude-local [agent/claude-local]")
i=0
for pane in "$p1" "$p2" "$p3" "$p4"; do
  tmux set-option -p -t "$pane" allow-set-title off 2>/dev/null || true
  tmux select-pane -t "$pane" -T "${titles[$i]}"
  tmux set-option -p -t "$pane" @agent "${agents[$i]}"
  i=$((i + 1))
done

# send-keys (not the pane's initial command) so each pane keeps its shell
# after the agent exits; you can restart it in place.
if [ "$START" = 1 ]; then
  tmux send-keys -t "$p2" "$CMD_CODEX" C-m
  tmux send-keys -t "$p3" "$CMD_OPENCODE" C-m
  tmux send-keys -t "$p4" "$CMD_CLAUDE_LOCAL" C-m
  tmux send-keys -t "$p1" "$CMD_LEAD" C-m
else
  i=0
  for pane in "$p1" "$p2" "$p3" "$p4"; do
    tmux send-keys -t "$pane" "$(pane_env "${titles[$i]%% *}") :" C-m
    i=$((i + 1))
  done
fi
tmux select-pane -t "$p1"

# Window 1: GPU monitor, system monitor, watchdog (short strip at the bottom).
m1=$(tmux new-window -d -P -F '#{pane_id}' -t "$SESSION:1" -n monitor -c "$REPO")
m2=$(tmux split-window -v -P -F '#{pane_id}' -t "$m1" -c "$REPO")
m3=$(tmux split-window -v -l 5 -P -F '#{pane_id}' -t "$m2" -c "$REPO")
tmux select-pane -t "$m1" -T "gpu: $CMD_GPU"
tmux select-pane -t "$m2" -T "system: $CMD_SYS"
tmux select-pane -t "$m3" -T "watchdog"
tmux set-option -w -t "$SESSION:monitor" pane-border-status top
tmux set-option -w -t "$SESSION:monitor" pane-border-format ' #{pane_title} '
tmux send-keys -t "$m1" "$CMD_GPU" C-m
tmux send-keys -t "$m2" "$CMD_SYS" C-m
[ "$START" = 1 ] && tmux send-keys -t "$m3" "$CMD_WATCHDOG" C-m

# Window 2: owner control shell in the main checkout. Nothing is run in it.
c1=$(tmux new-window -d -P -F '#{pane_id}' -t "$SESSION:2" -n control -c "$REPO")
tmux select-pane -t "$c1" -T "control (owner) [$BASE] $REPO"
tmux set-option -w -t "$SESSION:control" pane-border-status top
tmux set-option -w -t "$SESSION:control" pane-border-format ' #{pane_title} '
tmux send-keys -t "$c1" "export OPENDEVENGINE_AGENT=owner OPENDEVENGINE_BOARD=$(q "$BOARD") OPENDEVENGINE_SESSION=$(q "$SESSION") OPENDEVENGINE_DEV_PYTHON=$(q "$DEV_PYTHON")" C-m

for pane in "$m1" "$m2" "$m3" "$c1"; do
  tmux set-option -p -t "$pane" allow-set-title off 2>/dev/null || true
done
tmux select-window -t "$SESSION:0"

echo "session '$SESSION' ready: 0 agents (lead | codex / opencode | claude-local), 1 monitor, 2 control"
attach
