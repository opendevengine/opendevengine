# AGENTS.md — OpenDevEngine

Rules for AI coding agents that work on this repository (Claude Code, Codex, opencode).
`README.md`, `CONTRIBUTING.md` and `SECURITY.md` describe the product and its boundaries.
These rules apply to the agents that *develop* OpenDevEngine. They are not the runtime
agents that OpenDevEngine itself launches, which must never load these files, the board
or any development-agent configuration.

## Hard rules
- Keep the safety boundaries in `CONTRIBUTING.md`: Ask never runs repository code; credentials
  only in the OS vault; source leaves the machine only after opt-in; sessions run in containers
  without network; GitHub writes only as draft PRs on `opendevengine/…` branches. Do not weaken
  host/origin checks, the `127.0.0.1` binding, provider endpoint validation or execution
  containment, not even to make a test pass. Relaxing any of them is an owner decision.
- Never read, print, log or commit credentials: provider API keys, `claude`/`codex`/`gh` logins,
  keyring entries, `.env` files, SSH keys.
- No paid or live model calls (Anthropic, OpenAI, a real Ollama inference, `plan_evaluation`
  with a real key) and no Docker-backed tests without owner approval. The default test suite
  uses fakes and never needs the network.
- No new runtime dependency; stdlib first; no frontend build step.
- Git: integration branch is `main`. Changes reach `main` only through pull requests the owner
  merges. Never push `main`, never force-push, never delete branches or worktrees, never
  rewrite someone else's branch.
- `scripts/agent_guard.py` enforces most of this as a PreToolUse hook. A block means: stop,
  do not work around it, report it.

## Commands
- Python tests: `python -m unittest discover -s tests`
- UI tests: `OPENDEVENGINE_TEST_PYTHON="$(command -v python)" node --test tests/ui/*.test.mjs`
- Guard tests only: `python -m unittest tests.test_agent_guard`
- In the multi-agent workspace use `"$OPENDEVENGINE_DEV_PYTHON"` instead of `python`
  (the shared venv of the main checkout, set by the launcher).
- Commit messages: Conventional Commits (`feat(ask): …`, `fix(providers): …`).

## Multi-agent mode
Four agents share this repository through the tmux session `opendevengine-agents`
(`scripts/agents_workspace.sh`). The protocol is in `agents/PROTOCOL.md`, and your role
prompt is `agents/prompts/<you>.md`. Read both once per session.

## Style (token efficiency, always on)
Caveman mode in chat, board files and agent messages: drop articles, filler, pleasantries
and hedging. Fragments OK. Keep exact technical terms, numbers, paths and errors.
Write normal, clear English in code, comments, commits, PR descriptions, documentation,
test names and every message to the owner about a gate or a decision.
Read only the files you need. Prefer `grep`/`sed -n` ranges over whole files. Do not paste
large outputs; summarize them, and keep the full log on disk.
