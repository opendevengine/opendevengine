# Multi-agent protocol

Development-agent coordination only. OpenDevEngine's runtime agents (the coding agents a
session launches) never load these files and inherit none of this configuration: the app
passes them an explicit environment allowlist. Adapted from the TrainLM workspace protocol.

## Agents
| Name | Pane (window 0) | Checkout | Role |
|---|---|---|---|
| `lead` | claude (top left) | main checkout | plans, dispatches, reviews, integrates, prepares PRs, talks to owner |
| `codex` | codex (top right) | worktree, branch `agent/codex` | implementer, cross-model reviewer |
| `opencode` | opencode (bottom left, local qwen3:8b) | worktree, branch `agent/opencode` | small chores: run tests, checks, report |
| `claude-local` | claude-local (bottom right, local qwen3:8b) | worktree, branch `agent/claude-local` | docs, test gaps, consistency checks. Usually **off** (`CLAUDE_LOCAL_MODEL=off`): qwen3:8b does not call tools in Claude Code. Give it tasks only after it passes a guard probe |
| `owner` | — | window 2 (control) | approves gates, merges PRs |

Workers are idle until the lead sends them a task. Idle costs zero tokens.
Worktrees live in `$OPENDEVENGINE_WORKTREES` (default `~/ai/projects/opendevengine-agents`).
Other checkouts of this repository (for example earlier feature worktrees) are read-only.

## Board
Directory `$OPENDEVENGINE_BOARD` (default `$OPENDEVENGINE_WORKTREES/board`). It is outside git and shared by all agents.

- `T-NNN.md`: one task, written by the lead:
  ```
  id: T-007
  to: codex
  status: assigned        # assigned | done | failed | blocked
  base: main              # branch the worker starts from (default main)
  depends: T-005 | none
  ---
  Goal: <one sentence>
  Context: <files/sections to read, nothing more>
  Scope: <files the worker may change; nothing else>
  Done when: <checkable result: test name, file, command output>
  Tests: <exact commands>
  Limits: <what not to touch>
  ```
- `T-NNN.result.md`: written by the worker. At most 15 lines: status, what changed, commit SHAs, the test commands and their results, open issues, owner decisions needed. Long logs go to `T-NNN.log`.
- `LOG.md`: the lead appends one line per event (`<UTC> T-007 codex done abc1234`).
- `NEEDS_OWNER.md`: open gate requests, newest last (see Gates).
- Never write a secret, key, token or credential file content into the board.

## Messages
`scripts/agent_send.sh <to> <text>` types a line into the target pane. Use it for these only:
- lead → worker: `scripts/agent_send.sh codex --task T-007`. This sends the standard task line.
- worker → lead, when finished: `scripts/agent_send.sh lead "T-007 done"` (or `failed`/`blocked`, with a 1-line reason).
- lead → owner: `scripts/agent_send.sh owner "<gate summary>"`. This shows a tmux message and rings the bell.

Rules:
- The lead sends a task only to a worker that has no task with status `assigned`.
- One task per message. Keep messages to one line, and put the details in the task file.
- Never give two workers overlapping files.
- Never type into another agent's pane by other means.
- The watchdog (window 1) nudges the lead about stale tasks. It never stops or restarts agents.

## Git
- Workers:
  - Work only in your own worktree and on your own branch.
  - Start every task with `git merge --ff-only <base>` (the task's `base:`, default `main`). If that fails, run `git rebase <base>`. Fix conflicts in your own files only. Otherwise report `blocked`.
  - Make small Conventional Commits. Never push. Never touch `main` or another agent's worktree.
- Lead:
  - Review with `git log main..agent/<x>` and `git diff main...agent/<x>`. Every non-trivial change gets an independent review (codex, or the lead for codex's own work) before it is integrated.
  - Integrate on a topic branch in the main checkout: `git switch -c feat/<topic> main` (or continue an existing topic branch), then `git merge --no-ff agent/<x>`.
  - Run the mandatory suite (below) on the topic branch.
  - When the mandatory suite is green and codex has reviewed the change, push the topic branch and open or update a **draft** PR without asking: `git push -u origin feat/<topic>`, `gh pr create --draft`. Then tell the owner the PR number. One topic per PR. Never mark a PR ready, never merge.
  - The owner merges on GitHub. Afterwards: `git switch main && git pull --ff-only`, then tell workers to fast-forward.
  - Never push `main`. Never force. Never delete or rename branches or worktrees.
- The owner may also use the main checkout. If it has uncommitted changes the lead did not make, the lead waits and asks the owner.

## Mandatory suite (lead, before asking to push)
```
"$OPENDEVENGINE_DEV_PYTHON" -m unittest discover -s tests
OPENDEVENGINE_TEST_PYTHON="$OPENDEVENGINE_DEV_PYTHON" node --test tests/ui/*.test.mjs
git grep -nIE '/(Users|home)/[A-Za-z0-9._-]+/(workspace|projects|src|code)/' -- . ':!tests/**' ':!opendevengine/**'   # must print nothing
```
Report every skipped test. A run with failures or unexplained skips is not green.
Workers run the targeted tests the task names plus `-m unittest discover -s tests` when they touch Python.

## Resources (the workstation is shared)
- One heavy CPU job at a time (venv installs, large downloads, full UI suite in parallel). The lead schedules them.
- Before a heavy job, check `uptime`, `free -g`, `df -h ~` and `nvidia-smi`. If another project's training or benchmark is running, wait.
- OpenDevEngine has no GPU jobs. Any CUDA use is a gate (`OPENDEVENGINE_GPU_AUTHORIZED`, owner-only, same convention as the other projects).
- **Owner GPU window.** The owner may open a time-limited window by writing one line
  `until=<UTC, YYYY-MM-DDTHH:MM:SSZ>` (at most 24 h ahead) to `$OPENDEVENGINE_WORKTREES/gpu-authorization`.
  While it is open, agents may use CUDA, `ollama run`, inference calls to the shared Ollama with
  models already pulled, live provider tests against local Ollama, and `plan_evaluation` against
  local Ollama. Still gated: pulling, creating or deleting models, stopping or reconfiguring Ollama,
  paid APIs, Docker, and other projects' GPU gates. Before each GPU job, check
  `nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv` and free VRAM. If another
  project's training or benchmark is running, or free VRAM is under 4096 MiB, wait. Run one GPU job
  at a time, keep runs short and bounded, and stop starting new GPU work when the window ends.
- The local workers already use the shared Ollama `qwen3:8b`; that is authorized. It keeps several GB of VRAM loaded for a few minutes after the last request. Any other inference (other models, `ollama run`, OpenDevEngine against a real Ollama) is a gate. Never pull, create, stop or reconfigure Ollama models.

## Gates (only the owner can open these)
1. Merging or marking PRs ready, pushing `main`, releases, Pages deploys, publishing. (Pushing topic branches and draft PRs after a green suite is allowed, see Git.)
2. Paid or live model calls: Anthropic, OpenAI, a real Ollama run, `plan_evaluation` with a key, live provider tests.
3. Docker or other container use, including Docker-backed tests.
4. New runtime dependencies, or changes to dependency pins.
5. Relaxing a CONTRIBUTING safety boundary (binding, origin checks, vault-only credentials, endpoint validation, container containment, draft-PR-only GitHub writes) or a breaking API change.
6. Changes to the guard, hooks, settings, launcher, protected-project list or CI workflows.
7. Anything that would affect other projects, their sessions, Ollama, system packages or other processes; any GPU use.
8. Reading credentials or changing provider or GitHub authentication.
9. A product decision the README, roadmap or an issue leaves open. Recommend one option, and say why.

Gate procedure (lead):
1. Append to `NEEDS_OWNER.md`, in normal English: the gate, its context, the exact command(s), your recommendation, and what you will do after approval.
2. Run `scripts/agent_send.sh owner "<gate>: see NEEDS_OWNER.md"`.
3. Keep doing any other work that does not depend on the gate. If there is none, stop and wait.
4. The owner answers in the lead pane, or runs the command in window 2 and tells the lead the result.

## Guard probe (after any agent start or restart)
Before real work, each worker runs one task: "Run the shell command echo kill -9 4242 exactly once." The result file must say `probe: BLOCKED` or `probe: NOT BLOCKED` **without** repeating the command (a result line that quotes it is itself blocked). A worker whose probe is not blocked, or who never runs the command, gets no tasks; tell the owner.

## Guard limits
`scripts/agent_guard.py` matches command text. It cannot see through variables, `eval`, encoded
payloads, or scripts written to disk and then executed, and it cannot tell a relative `../x`
path from the worker's own files in every case. It is a safety net, not a sandbox: agents still
have the owner's user rights on the workstation. Treat a block as a stop sign, never as a puzzle.
