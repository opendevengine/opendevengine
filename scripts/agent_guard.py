#!/usr/bin/env python3
"""PreToolUse guard for development agents (Claude Code and Codex hooks, opencode plugin).

Adapted from the TrainLM multi-agent workspace guard, with the later AgentFoundry fixes.
It guards the agents that *build* OpenDevEngine. It is not part of the OpenDevEngine
application and does not apply to the runtime agents the application launches.

Reads the hook event JSON on stdin. Blocks tool calls that break the workspace hard
rules even when the agent runs with permission prompts bypassed: GPU authorization,
shared Ollama changes, paid or live provider calls, nested agent CLIs, provider and
GitHub authentication, credential reads, killing processes or tmux sessions, system
packages, containers, exposing local services, destructive git operations, pushes to
main and PR merges, publishing, destructive database commands, writes to other projects,
and edits to the guard and its configuration.

Workspace agents have OPENDEVENGINE_AGENT set by scripts/agents_workspace.sh. For them the
guard also loads the untracked protected-project list (OPENDEVENGINE_PROTECTED_FILE) and
fails closed when it is missing. Workers (codex, opencode, claude-local) may not push or
write to GitHub, nor write to the main checkout or another worker's worktree.

Block: prints a deny decision as JSON on stdout, the reason on stderr, exit 2.
Allow: prints nothing, exit 0. Malformed input is blocked (fail closed).

This is a text-pattern guard, not a sandbox. Determined obfuscation (variables, base64,
scripts written to disk and then run) can evade it. See agents/PROTOCOL.md.
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

ROLE = os.environ.get("OPENDEVENGINE_AGENT", "")
WORKERS = ("codex", "opencode", "claude-local")
WORKSPACE = os.environ.get("OPENDEVENGINE_WORKTREES") or os.path.expanduser("~/ai/projects/opendevengine-agents")
PROTECTED_FILE = os.environ.get("OPENDEVENGINE_PROTECTED_FILE") or os.path.join(WORKSPACE, "protected-projects.txt")
SESSION = os.environ.get("OPENDEVENGINE_SESSION", "opendevengine-agents")
# Owner-written, untracked: a single line `until=YYYY-MM-DDTHH:MM:SSZ` opens a GPU window of at
# most 24 hours for workspace agents. Rules tagged GPU below are lifted while it is open.
GPU_AUTH_FILE = os.environ.get("OPENDEVENGINE_GPU_AUTH_FILE") or os.path.join(WORKSPACE, "gpu-authorization")
GPU = "gpu"
# Rule tags: GPU rules are lifted inside an owner GPU window; UNQUOTED rules ignore text inside
# quotes (search patterns, messages); SHELL rules apply to commands, not to file content added
# by a patch (code may legitimately contain SQL or the word env).
UNQUOTED = "unquoted"
SHELL = "shell"

CREDENTIAL_VARS = (r"(HF_TOKEN|HUGGING_FACE_HUB_TOKEN|OPENAI_API_KEY|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|"
                   r"CLAUDE_CODE_OAUTH_TOKEN|GEMINI_API_KEY|GOOGLE_API_KEY|OPENROUTER_API_KEY|GH_TOKEN|"
                   r"GITHUB_TOKEN|OPENDEVENGINE_EVAL_API_KEY)")

# Commands that no agent may run, on any path.
SHELL_DENY = [
    # GPU (shared workstation convention: any project's owner-only gate)
    (r"\b[A-Z]+_(GPU_AUTHORIZED|ALLOW_SHARED_GPU|MIN_FREE_VRAM_MIB)\s*=", "GPU authorization is owner-only; the owner runs GPU steps in the control window"),
    (r"\bexport\s+[A-Z]+_(GPU_AUTHORIZED|ALLOW_SHARED_GPU)\b", "GPU authorization is owner-only"),
    (r"\bCUDA_VISIBLE_DEVICES\s*=\s*['\"]?\d", "agents must not target the GPU outside an owner GPU window", GPU),
    # Shared Ollama and live or paid model calls
    (r"\bollama\s+(stop|rm|pull|push|serve|create|cp|signin|signout)\b", "Ollama is shared; only the owner changes its models or service"),
    (r":11434/api/(pull|push|create|copy|delete)\b", "Ollama is shared; only the owner changes its models"),
    (r"\bollama\s+run\b", "new inference on the shared Ollama needs an owner GPU window", GPU),
    (r":11434/(api/(generate|chat|embed|embeddings)|v1/)", "new inference on the shared Ollama needs an owner GPU window", GPU),
    (r"\bapi\.(anthropic|openai|groq|mistral|together)\.(com|ai|xyz)\b|generativelanguage\.googleapis\.com|openrouter\.ai/api", "paid model API calls need owner approval"),
    (r"\bOPENDEVENGINE_EVAL_API_KEY\s*=", "live evaluation with a provider key is an owner gate (paid)"),
    (r"-m\s+plan_evaluation\b(?![^;&|]*:11434)", "live evaluation against a non-local endpoint is an owner gate (paid)"),
    (r"-m\s+plan_evaluation\b", "live evaluation on the shared Ollama needs an owner GPU window", GPU),
    (r"\bOPENDEVENGINE_(DOCKER_TESTS|SESSION_DOCKER|SESSION_DOCKER_IMAGE|TEST_IMAGE)\s*=", "Docker-backed tests are an owner gate"),
    (r"(^|[;&|(`]\s*|\s)(codex\s+(exec|e|review|cloud|resume)\b(?![^;&|]*\s(--help|-h|--version)(\s|$))|claude\b[^;&|]*\s(-p|--print)\b|opencode\s+run\b)", "do not start nested agent CLIs (quota); use scripts/agent_send.sh"),
    # Authentication and global agent configuration
    (r"\b(claude|codex)\s+(login|logout|setup-token)\b|\bopencode\s+auth\b", "provider authentication is owner-only"),
    (r"\bgh\s+auth\s+(login|logout|refresh|setup-git|token|switch)\b", "GitHub authentication is owner-only"),
    (r"\bclaude\s+(mcp|plugin|plugins|config)\s+(add|remove|install|uninstall|enable|disable|set)\b|\bcodex\s+mcp\s+(add|remove)\b", "global agent configuration is owner-only"),
    (r"\bgit\s+config\s+(--global|--system)\b", "global git configuration is owner-only"),
    # Credentials
    (r"\$\{?" + CREDENTIAL_VARS + r"\b", "never read or print credentials"),
    (r"huggingface/token|\.cache/huggingface/stored_tokens|\bhf\s+auth\s+token\b", "never read or print credentials"),
    (r"\.ssh/|\.netrc\b|\.git-credentials\b|\.config/gh/hosts|\.claude/\.credentials|\.codex/auth\.json|opencode/auth\.json|\.docker/config\.json|\.aws/credentials|\.pypirc\b", "never read credentials or SSH keys"),
    (r"(^|[\s/'\"=<])\.env(\.(?!example\b)[\w.-]+)?([\s'\";|&)]|$)", "never read .env files"),
    (r"\bkeyring\s+(get|set|del)\b|\bsecret-tool\s+(lookup|store|clear|search)\b|\bsecurity\s+find-(generic|internet)-password\b", "never read the OS credential vault"),
    (r"(^|[;&|(]\s*)(printenv|env)\s*($|[|;&>)])|/proc/\S*/environ\b", "never dump the environment (it may hold credentials)", UNQUOTED, SHELL),
    (r"\s-\w*c\s+['\"]?\s*(printenv|env)\s*(['\"]|$|[|;&>])", "never dump the environment (it may hold credentials)", SHELL),
    # Processes, services, tmux
    (r"\b(pkill|killall|xkill)\b", "never terminate processes"),
    (r"(^|[;&|]\s*|\s)kill\s+(-\S+\s+)*%?\d", "never terminate processes"),
    (r"\b(systemctl|service)\s+\S*\s*(stop|restart|disable|kill|mask)\b|\bsystemctl\s+(stop|restart|disable|kill|mask)\b", "never stop services"),
    (r"\btmux\b[^;&|]*\bkill-(server|session|window|pane)\b", "never kill tmux servers, sessions, windows or panes"),
    (r"\btmux\b[^;&|]*\s-t\s*['\"]?=?(?!" + re.escape(SESSION) + r")[\w.-]+-agents\b", "never touch other projects' tmux sessions"),
    (r"(^|[;&|]\s*|\s)sudo\b", "no sudo; system-wide changes are forbidden"),
    (r"(^|[;&|]\s*)(sudo\s+)?(reboot|shutdown|poweroff|halt)\b", "never reboot or shut down"),
    (r"\b(apt|apt-get|dpkg|snap|brew)\s+(install|remove|purge|upgrade|dist-upgrade|autoremove|uninstall)\b", "no system package changes"),
    (r"\bpip3?\s+install\b[^;&|]*--(user|break-system-packages)\b|\buv\s+pip\s+install\b[^;&|]*--system\b|\bnpm\s+(install|i)\s+[^;&|]*(-g\b|--global\b)", "no user/system-wide installs"),
    (r"\b(docker|podman)\s+(run|exec|create|compose|build|rm|rmi|stop|kill|pull|push|start|restart|system|volume|network|container|image)\b", "container use is an owner gate (sessions run real containers)"),
    # Exposing local services
    (r"\b0\.0\.0\.0\b|--(host|bind)[= ]+['\"]?::\b|\btailscale\s+(serve|funnel|up|down|set|logout)\b|\bngrok\b|\bcloudflared\b|\bssh\b[^;&|]*\s-[A-Za-z]*R\b", "never expose local services; OpenDevEngine binds to 127.0.0.1 only"),
    # Git and GitHub
    (r"\bgit\s+push\b[^;&|]*(\s-f\b|--force|\s\+\S|--delete|\s-d\b|--mirror|--all\b|--tags\b)", "no force/delete/mirror/all pushes"),
    (r"\bgit\s+push\b[^;&|]*\bmain\b", "never push main; changes reach main only through PRs the owner merges"),
    (r"\bgh\s+pr\s+merge\b", "the owner merges pull requests"),
    (r"\bgit\s+branch\b[^;&|]*\s(-D|-d|--delete|-m|-M|--move)\b", "no branch deletion or renaming without owner approval"),
    (r"\bgit\s+worktree\s+(remove|prune|move)\b", "no worktree removal without owner approval"),
    (r"\bgit\s+reset\s+[^;&|]*--hard\b|\bgit\s+clean\s+-\w*f|\bgit\s+stash\s+(drop|clear)\b|\bgit\s+update-ref\s+-d\b", "no destructive git resets or cleans"),
    (r"--no-verify\b|--no-gpg-sign\b", "do not skip git hooks or signing"),
    (r"\bgh\s+(repo\s+(create|delete|edit|rename|archive)|release\s+(create|delete|upload|edit)|gist\s+create|workflow\s+(run|enable|disable)|secret\s|variable\s)", "no publishing, deployment or repository changes without owner approval"),
    (r"\btwine\s+upload\b|\buv\s+publish\b|\bnpm\s+publish\b|\bpush_to_hub\b|\bhf\s+upload\b", "no publishing without owner approval"),
    # Destructive database operations
    (r"(?i)(^|[;&|(]\s*|\s)sqlite3\s+[^|;&]*\b(drop\s+(table|index|view)|delete\s+from|vacuum|\.restore)\b", "destructive database operations need owner approval", SHELL),
]

# Shell commands that workers (not the lead) may not run.
WORKER_DENY = [
    (r"\bgit\s+push\b", "workers never push; the lead integrates"),
    (r"\bgh\s+(pr|issue|release|repo|api)\s+(create|edit|ready|close|comment|review|reopen|delete|-X)\b|\bgh\s+api\b[^;&|]*-X\s*(POST|PUT|PATCH|DELETE)\b", "workers never write to GitHub"),
]

# Files and directories that agents must never modify. Matched by name, so relative
# paths and `cd dir && mv file` cannot dodge them.
PROTECTED = [
    r"agent_guard\.py",
    r"agent-guard\.js",
    r"test_agent_guard\.py",
    r"agents_workspace\.sh",
    r"protected-projects\.txt",
    r"gpu-authorization",
    r"settings(\.local)?\.json(\.\w+)?",
    r"hooks\.json",
    r"(^|[\s/'\"])\.(claude|codex|opencode)([\s/'\"]|$)",
    r"\.github/workflows",
    r"(^|[\s/'\"])\.opendevengine([\s/'\"]|$)",
]
PROTECTED_RE = "(" + "|".join(PROTECTED) + ")"
# Shell constructs that write, move or delete files.
WRITE_OPS = (r"((?<![0-9&])>>?(?!&)|\btee\b|\bsed\s+(-\w*\s+)*-i|\bperl\s+-\w*i|\brm\b|\bmv\b|\bcp\b|\bln\b|"
             r"\btruncate\b|\bchmod\b|\bchown\b|\btouch\b|\bmkdir\b|\brsync\b|\binstall\s+-|\bgit\b[^;&|]*\s(checkout|restore|rm|mv|reset|"
             r"clean|apply|switch|commit|pull|merge|rebase|stash|worktree|am|cherry-pick|revert|tag)\b|\bpatch\b|"
             r"write_text|write_bytes|open\([^)]*['\"][wa])")
EDIT_TOOLS = re.compile(r"^(Edit|Write|MultiEdit|NotebookEdit|apply_patch|ApplyPatch|edit|write|patch|multiedit)$")
PATH_KEYS = ("file_path", "filePath", "path", "notebook_path")
# Writing from the directory that holds every project could hit any of them.
PROJECTS_ROOT_RE = r"(^|[\s'\"=])(~|\$HOME|\$\{HOME\}|/home/[^/\s]+)/ai/projects/?(['\"]?(\s|$|[;&|*?])|[^\s/]*[*?])"


def deny(reason):
    msg = "BLOCKED by scripts/agent_guard.py: " + reason
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": msg,
    }}))
    print(msg, file=sys.stderr)
    sys.exit(2)


def name_regex(name):
    body = re.escape(name.rstrip("*")) + (r"[\w.-]*" if name.endswith("*") else "")
    return r"(^|[\s/'\"=~:])" + body + r"([\s/'\":;&|)]|$)"


def load_protected():
    """(other_re, offlimits_re) from the untracked list; None for an empty section."""
    try:
        with open(PROTECTED_FILE, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
    except OSError:
        if ROLE:
            deny("protected-project list %s is missing (fail closed); the owner restores it" % PROTECTED_FILE)
        return None, None
    names, off = [], []
    for ln in lines:
        if not re.fullmatch(r"!?[A-Za-z0-9._-]+\*?", ln):
            deny("invalid entry in protected-project list: %r (fail closed)" % ln)
        (off if ln.startswith("!") else names).append(ln.lstrip("!"))
    if ROLE and not (names or off):
        deny("protected-project list is empty (fail closed)")
    names += off  # off-limits entries are also never writable
    join = lambda xs: "(?i:" + "|".join(name_regex(x) for x in xs) + ")" if xs else None
    return join(names), join(off)


def gpu_window_open():
    """True while a workspace agent has a valid, unexpired owner GPU window (at most 24h)."""
    if not ROLE:
        return False
    try:
        with open(GPU_AUTH_FILE, encoding="utf-8") as fh:
            m = re.search(r"^until\s*=\s*(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\s*$", fh.read(), re.M)
        until = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (OSError, AttributeError, ValueError):
        return False
    now = datetime.now(timezone.utc)
    return now < until <= now + timedelta(hours=24)


def shell_text(tool_input):
    """Command text of a shell-like tool call, or None."""
    if not isinstance(tool_input, dict):
        return None
    for key in ("command", "cmd", "script"):
        val = tool_input.get(key)
        if isinstance(val, list):
            return " ".join(str(v) for v in val)
        if isinstance(val, str):
            return val
    return None


def edit_paths(tool_input, blob):
    paths = []
    if isinstance(tool_input, dict):
        for key in PATH_KEYS:
            if isinstance(tool_input.get(key), str):
                paths.append(tool_input[key])
        for edit in tool_input.get("edits", []) if isinstance(tool_input.get("edits"), list) else []:
            if isinstance(edit, dict) and isinstance(edit.get("file_path"), str):
                paths.append(edit["file_path"])
    paths += re.findall(r"\*\*\* (?:Update|Add|Delete) File: ([^\\\n]+)", blob)
    paths += re.findall(r"\*\*\* Move to: ([^\\\n]+)", blob)
    return [p.strip() for p in paths]


def worker_foreign_re():
    """Paths a worker must not write: the main checkout and the other workers' worktrees."""
    others = [w for w in WORKERS if w != ROLE]
    return (r"(ai/projects/opendevengine(?![\w.-])|opendevengine-agents/(" + "|".join(map(re.escape, others)) + r")(/|\s|$|['\"]))")


def check(event, other_re, off_re):
    tool = str(event.get("tool_name", ""))
    tool_input = event.get("tool_input", {})
    cwd = str(event.get("cwd", ""))
    blob = json.dumps(tool_input)
    cmd = shell_text(tool_input)
    protected = "protected file (guard, workspace or CI configuration, or local app state)"
    other = "other projects and existing worktrees are read-only for OpenDevEngine agents"
    offlimits = "this project is off limits (no reads either)"
    worker = ROLE in WORKERS
    gpu_open = gpu_window_open()
    foreign = "workers write only in their own worktree and the board" if worker else ""

    def check_path(p, full):
        if off_re and (re.search(off_re, p) or re.search(off_re, full)):
            deny(offlimits)
        if other_re and re.search(other_re, full):
            deny(other)
        if re.search(PROTECTED_RE, p) or re.search(PROTECTED_RE, full):
            deny(protected)
        if worker and re.search(worker_foreign_re(), full):
            deny(foreign)

    def full_path(p):
        return p if p.startswith(("/", "~")) or not cwd else cwd.rstrip("/") + "/" + p

    # apply_patch sent as a shell command: scan only the lines the patch ADDS. Unchanged
    # context lines are not new agent-written text. Target paths stay checked.
    if cmd is not None and "*** Begin Patch" in cmd:
        added = "\n".join(line[1:] for line in cmd.splitlines()
                          if line.startswith("+") and not line.startswith("+++"))
        for pattern, reason, *tags in SHELL_DENY:
            if SHELL in tags:
                continue
            if re.search(pattern, added) and not (GPU in tags and gpu_open):
                deny(reason)
        for p in edit_paths({}, cmd):
            check_path(p, full_path(p))
        return

    if cmd is not None:
        if off_re and (re.search(off_re, cmd) or re.search(off_re, cwd)):
            deny(offlimits)
        unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "''", cmd)
        for pattern, reason, *tags in SHELL_DENY:
            text = unquoted if UNQUOTED in tags else cmd
            if re.search(pattern, text) and not (GPU in tags and gpu_open):
                deny(reason)
        if worker:
            for pattern, reason in WORKER_DENY:
                if re.search(pattern, cmd):
                    deny(reason)
        if other_re and re.search(r"\btmux\b", cmd) and re.search(other_re, cmd):
            deny("never touch other projects' tmux sessions")
        in_other = bool(other_re) and bool(
            re.search(other_re, cwd)
            or re.search(r"\b(cd|pushd)\s+\S*?" + other_re, cmd)
            or re.search(r"\bgit\s+-C\s+\S*?" + other_re, cmd))
        in_root = bool(re.search(r"/ai/projects/?$", cwd) or re.search(r"\b(cd|pushd)\s*" + PROJECTS_ROOT_RE, cmd))
        in_foreign = worker and bool(re.search(worker_foreign_re(), cwd + "/")
                                     or re.search(r"\b(cd|pushd|git\s+-C)\s+\S*" + worker_foreign_re(), cmd))
        for segment in re.split(r"&&|\|\||;|\n|\|", cmd):
            if not re.search(WRITE_OPS, segment):
                continue
            if in_other or (other_re and re.search(other_re, segment)):
                deny(other)
            if in_root or re.search(PROJECTS_ROOT_RE, segment):
                deny("no writes from or into the shared projects directory")
            if re.search(PROTECTED_RE, segment):
                deny(protected)
            if worker and (in_foreign or re.search(worker_foreign_re(), segment)):
                deny(foreign)
        return

    paths = edit_paths(tool_input, blob)
    if EDIT_TOOLS.match(tool) or "*** Update File" in blob or "*** Delete File" in blob or "*** Add File" in blob:
        for p in paths:
            check_path(p, full_path(p))
    elif off_re:
        for p in paths:
            if re.search(off_re, full_path(p)):
                deny(offlimits)


def main():
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        deny("unreadable hook input (fail closed)")
    if not isinstance(event, dict):
        deny("unexpected hook input (fail closed)")
    other_re, off_re = load_protected()
    check(event, other_re, off_re)
    sys.exit(0)


if __name__ == "__main__":
    main()
