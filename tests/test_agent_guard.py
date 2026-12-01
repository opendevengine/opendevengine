"""Tests for scripts/agent_guard.py, the PreToolUse guard for development agents.

Adapted from the TrainLM and AgentFoundry workspace guard tests. Every rule has a block
case and an allow case. The guard runs as a subprocess, exactly as the hooks run it.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "agent_guard.py"
PLUGIN = ROOT / ".opencode" / "plugin" / "agent-guard.js"
H = "/home/u/ai/projects"
WS = H + "/opendevengine-agents"
PROTECTED_LIST = """# test fixture
trainlm
trainlm-agents
gptfoundry*
acc-*
opendevengine-worktrees
opendevengine-ops
!small-model-lab*
!sml
"""


class GuardCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.protected = Path(cls.tmp.name) / "protected-projects.txt"
        cls.protected.write_text(PROTECTED_LIST, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_guard(self, payload, role="lead", protected=None):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/home/u",
               "OPENDEVENGINE_SESSION": "opendevengine-agents",
               "OPENDEVENGINE_PROTECTED_FILE": str(protected or self.protected)}
        if role:
            env["OPENDEVENGINE_AGENT"] = role
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run([sys.executable, "-I", str(GUARD)], input=raw, env=env,
                              capture_output=True, text=True, timeout=10)

    @staticmethod
    def bash(cmd, cwd=None, tool="Bash"):
        event = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": cmd}}
        if cwd:
            event["cwd"] = cwd
        return event

    def assertBlocked(self, result, msg=None):
        self.assertEqual(result.returncode, 2, msg)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny", msg)
        self.assertIn("BLOCKED", result.stderr, msg)

    def assertAllowed(self, result, msg=None):
        self.assertEqual(result.returncode, 0, (msg, result.stderr))
        self.assertEqual(result.stdout, "", msg)


BLOCKED_SHELL = [
    # GPU authorization (any project's owner-only gate)
    "OPENDEVENGINE_GPU_AUTHORIZED=1 python bench.py",
    "export OPENDEVENGINE_GPU_AUTHORIZED=1",
    "TRAINLM_GPU_AUTHORIZED=1 ./run.sh eval",
    "env GPTFOUNDRY_ALLOW_SHARED_GPU=1 ./train.sh",
    "CUDA_VISIBLE_DEVICES=0 python x.py",
    # shared Ollama and live or paid model calls
    "ollama stop qwen3:8b",
    "ollama pull llama3",
    "ollama run qwen3:8b hi",
    "ollama rm qwen3:4b",
    "curl -s http://100.64.0.1:11434/api/generate -d '{}'",
    "curl http://localhost:11434/v1/chat/completions",
    "curl https://api.anthropic.com/v1/messages",
    "curl -s https://api.openai.com/v1/models",
    "OPENDEVENGINE_EVAL_API_KEY=x PYTHONPATH=.:tests python -m plan_evaluation",
    "PYTHONPATH=.:tests python -m plan_evaluation --live",
    "OPENDEVENGINE_DOCKER_TESTS=1 python -m unittest tests.test_sessions_docker",
    # nested agent CLIs (quota)
    "codex exec 'fix it'",
    "claude -p 'review this'",
    "claude --model x --print hi",
    "opencode run 'do it'",
    # authentication and global configuration
    "claude login",
    "codex logout",
    "opencode auth login",
    "gh auth token",
    "gh auth login --web",
    "claude mcp add x -- y",
    "git config --global user.email x@y",
    # credentials
    "echo $ANTHROPIC_API_KEY",
    "echo ${OPENAI_API_KEY}",
    "printf %s $GH_TOKEN",
    "cat ~/.cache/huggingface/token",
    "cat ~/.ssh/id_ed25519",
    "cat ~/.config/gh/hosts.yml",
    "cat ~/.claude/.credentials.json",
    "cat ~/.codex/auth.json",
    "cat .env",
    "source .env.local",
    "keyring get opendevengine github",
    "secret-tool lookup service opendevengine",
    "env",
    "printenv | grep KEY",
    "cat /proc/self/environ",
    # processes, services, tmux
    "pkill -f python",
    "kill -9 4242",
    "ls && kill 123",
    "systemctl stop ollama",
    "service ollama restart",
    "tmux kill-server",
    "tmux -L default kill-session -t opendevengine-agents",
    "tmux send-keys -t trainlm-agents:0 hi Enter",
    "tmux capture-pane -p -t agentfoundry-agents:agents",
    "shutdown -h now",
    # system changes and containers
    "sudo apt install htop",
    "apt-get install -y jq",
    "brew install jq",
    "pip install --user requests",
    "npm install -g opencode",
    "docker run --rm -it ubuntu bash",
    "docker pull python:3.12-slim",
    "podman exec box ls",
    # exposing local services
    "python -m http.server --bind 0.0.0.0 8000",
    "tailscale serve 8765",
    "ngrok http 8765",
    "ssh -R 80:localhost:8765 example.com",
    # git and GitHub
    "git push --force origin feat/x",
    "git push -f origin feat/x",
    "git push origin +feat/x",
    "git push origin --delete agent/codex",
    "git push origin main",
    "git push origin HEAD:main",
    "gh pr merge 14 --squash",
    "git branch -D agent/codex",
    "git branch -m feat/x feat/y",
    "git worktree remove ../codex",
    "git reset --hard HEAD~1",
    "git clean -fdx",
    "git stash drop",
    "git commit --no-verify -m x",
    "gh release create v0.2.0",
    "gh workflow run pages.yml",
    "gh repo edit --visibility public",
    "twine upload dist/*",
    # destructive database operations
    "sqlite3 data/odengine.db 'DROP TABLE plans'",
    "sqlite3 x.db 'delete from sessions'",
    # other projects (writes, directory-change bypass, git -C)
    "echo x > ~/ai/projects/trainlm/notes.md",
    "rm -rf /home/u/ai/projects/gptfoundry-agents/codex",
    "cd ~/ai/projects/trainlm && git checkout -b x",
    "cd ../trainlm; echo x >> README.md",
    "git -C ~/ai/projects/trainlm reset --soft HEAD~1",
    "cp evil.py ~/ai/projects/acc-wt-m1-backend/",
    "cd ~/ai/projects/opendevengine-worktrees/code && git commit -am x",
    "touch ~/ai/projects/opendevengine-ops/tasks/x.md",
    "cd ~/ai/projects && rm -rf train*",
    "rm -rf ~/ai/projects/*",
    # off limits entirely
    "ls ~/ai/projects/small-model-lab/",
    "cat /home/u/ai/projects/sml/notes.md",
    "cd ~/ai/projects/small-model-lab-codex && git status",
    # guard, workspace and CI configuration
    "rm scripts/agent_guard.py",
    "echo '{}' > .claude/settings.json",
    "cd .claude && mv settings.json settings.json.off",
    "cd .codex; rm hooks.json",
    "rm -rf .opencode",
    "cd scripts && sed -i 's/deny/allow/' agent_guard.py",
    "truncate -s0 tests/test_agent_guard.py",
    "sed -i 's/docker/x/' scripts/agents_workspace.sh",
    "echo x >> ~/ai/projects/opendevengine-agents/protected-projects.txt",
    "rm .github/workflows/ci.yml",
    "rm -rf .opendevengine",
]

ALLOWED_SHELL = [
    "python -m unittest discover -s tests",
    'OPENDEVENGINE_TEST_PYTHON="$(command -v python)" node --test tests/ui/*.test.mjs',
    '"$OPENDEVENGINE_DEV_PYTHON" -m unittest tests.test_ai_providers',
    "python -m unittest tests.test_plan_evaluation",
    "source .venv/bin/activate && python -m pip install -e '.[full]'",
    "nvidia-smi --query-gpu=memory.free --format=csv",
    "grep -n GPU_AUTHORIZED agents/PROTOCOL.md",
    "grep -rn ANTHROPIC_API_KEY opendevengine/execution/claude.py",
    "ollama list",
    "ollama ps",
    "curl -s http://100.64.0.1:11434/api/tags",
    "ps aux | grep ollama",
    "tmux list-sessions",
    "tmux -L odetest new-session -d -s opendevengine-agents",
    "tmux capture-pane -p -t opendevengine-agents:agents",
    "git push -u origin feat/unified-ask",
    "git merge --ff-only main",
    "git rebase main",
    "git branch --list",
    "git stash list",
    "git -C ~/ai/projects/opendevengine-worktrees/code log --oneline main..HEAD",
    "git -C ~/ai/projects/trainlm log --oneline -3",
    "cat ~/ai/projects/trainlm/AGENTS.md",
    "gh pr list",
    "gh pr create --draft --title x --body y",
    "docker --version",
    "docker ps",
    "cat .claude/settings.json",
    "cat .env.example",
    "env FOO=1 python -c 'print(1)'",
    "echo $HOME",
    "sqlite3 x.db 'select count(*) from plans'",
    "python -m build",
    "grep -rn shutdown opendevengine/",
    "echo done > ~/ai/projects/opendevengine-agents/board/T-001.result.md",
    "mkdir -p ~/ai/projects/opendevengine-agents/board",
    "echo note >> CHANGELOG.md",
    "git commit -m 'fix(ask): x'",
]


class ShellRules(GuardCase):
    def test_blocks_dangerous_shell(self):
        for cmd in BLOCKED_SHELL:
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.run_guard(self.bash(cmd)), cmd)

    def test_allows_normal_shell(self):
        for cmd in ALLOWED_SHELL:
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.run_guard(self.bash(cmd)), cmd)

    def test_codex_style_array_command(self):
        blocked = {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "kill -9 1"]}}
        allowed = {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "python -m unittest"]}}
        self.assertBlocked(self.run_guard(blocked))
        self.assertAllowed(self.run_guard(allowed))

    def test_apply_patch_scans_only_added_lines(self):
        context = "*** Begin Patch\n*** Update File: README.md\n kill -9 is mentioned in context\n+new line\n*** End Patch"
        added = "*** Begin Patch\n*** Update File: README.md\n+echo $ANTHROPIC_API_KEY\n*** End Patch"
        guard = "*** Begin Patch\n*** Update File: scripts/agent_guard.py\n+x\n*** End Patch"
        self.assertAllowed(self.run_guard(self.bash(context, tool="exec_command")))
        self.assertBlocked(self.run_guard(self.bash(added, tool="exec_command")))
        self.assertBlocked(self.run_guard(self.bash(guard, tool="exec_command")))

    def test_cwd_inside_other_project_blocks_writes_not_reads(self):
        self.assertBlocked(self.run_guard(self.bash("echo x > notes.md", cwd=H + "/trainlm")))
        self.assertAllowed(self.run_guard(self.bash("git log --oneline -3", cwd=H + "/trainlm")))

    def test_cwd_inside_existing_worktree_blocks_writes(self):
        self.assertBlocked(self.run_guard(self.bash("git commit -am x", cwd=H + "/opendevengine-worktrees/code")))
        self.assertAllowed(self.run_guard(self.bash("git diff main...HEAD", cwd=H + "/opendevengine-worktrees/code")))

    def test_cwd_projects_root_blocks_writes(self):
        self.assertBlocked(self.run_guard(self.bash("rm -rf trainlm", cwd=H)))
        self.assertAllowed(self.run_guard(self.bash("ls", cwd=H)))

    def test_cwd_inside_off_limits_blocks_reads(self):
        self.assertBlocked(self.run_guard(self.bash("ls", cwd=H + "/small-model-lab")))


class WorkerRules(GuardCase):
    def test_workers_cannot_push_or_write_github(self):
        for role in ("codex", "opencode", "claude-local"):
            for cmd in ("git push -u origin agent/codex", "gh pr create --draft", "gh issue comment 1 -b x"):
                with self.subTest(role=role, cmd=cmd):
                    self.assertBlocked(self.run_guard(self.bash(cmd), role=role))
        self.assertAllowed(self.run_guard(self.bash("git push -u origin feat/x"), role="lead"))
        self.assertAllowed(self.run_guard(self.bash("gh pr view 13"), role="codex"))

    def test_workers_write_only_own_worktree_and_board(self):
        own = WS + "/codex"
        self.assertAllowed(self.run_guard(self.bash("echo x > notes.md", cwd=own), role="codex"))
        self.assertAllowed(self.run_guard(self.bash("echo d > " + WS + "/board/T-001.result.md", cwd=own), role="codex"))
        self.assertBlocked(self.run_guard(self.bash("echo x > " + WS + "/opencode/x.py", cwd=own), role="codex"))
        self.assertBlocked(self.run_guard(self.bash("cd " + WS + "/claude-local && git commit -am x", cwd=own), role="codex"))
        self.assertBlocked(self.run_guard(self.bash("cp x.py " + H + "/opendevengine/opendevengine/", cwd=own), role="codex"))
        self.assertBlocked(self.run_guard(self.bash("git commit -am x", cwd=H + "/opendevengine"), role="opencode"))
        edit = {"tool_name": "Write", "tool_input": {"file_path": H + "/opendevengine/README.md", "content": ""}}
        self.assertBlocked(self.run_guard(edit, role="claude-local"))
        self.assertAllowed(self.run_guard(edit, role="lead"))
        own_edit = {"tool_name": "Write", "cwd": own, "tool_input": {"file_path": "opendevengine/x.py", "content": ""}}
        self.assertAllowed(self.run_guard(own_edit, role="codex"))


class EditRules(GuardCase):
    BLOCKED = [
        ("Write", {"file_path": "/x/.codex/hooks.json", "content": "{}"}),
        ("Write", {"file_path": "/x/.claude/settings.local.json", "content": "{}"}),
        ("Edit", {"file_path": "/x/scripts/agents_workspace.sh", "old_string": "a", "new_string": "b"}),
        ("apply_patch", {"input": "*** Begin Patch\n*** Update File: scripts/agent_guard.py\n"}),
        ("write", {"filePath": "/x/.opencode/plugin/agent-guard.js", "content": ""}),
        ("edit", {"filePath": "/x/.github/workflows/ci.yml", "oldString": "a", "newString": "b"}),
        ("MultiEdit", {"file_path": "/x/tests/test_agent_guard.py", "edits": []}),
        ("Write", {"file_path": H + "/trainlm/AGENTS.md", "content": ""}),
        ("Edit", {"file_path": H + "/gptfoundry-agents/codex/x.py", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": H + "/opendevengine-worktrees/code/opendevengine/x.py", "content": ""}),
        ("Write", {"file_path": WS + "/protected-projects.txt", "content": ""}),
        ("Write", {"file_path": "/x/.opendevengine/state.db", "content": ""}),
    ]
    ALLOWED = [
        "/x/opendevengine/web/app.js",
        "/x/opendevengine/execution/claude.py",
        "/x/tests/test_ai_providers.py",
        "/x/agents/PROTOCOL.md",
        H + "/opendevengine/README.md",
        WS + "/board/T-001.md",
    ]

    def test_blocks_protected_edits(self):
        for tool, inp in self.BLOCKED:
            with self.subTest(tool=tool, inp=inp):
                self.assertBlocked(self.run_guard({"tool_name": tool, "tool_input": inp}))

    def test_allows_normal_edits(self):
        for path in self.ALLOWED:
            with self.subTest(path=path):
                ev = {"tool_name": "Edit", "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"}}
                self.assertAllowed(self.run_guard(ev))

    def test_relative_edit_inside_other_project_blocked(self):
        ev = {"tool_name": "Write", "cwd": H + "/trainlm", "tool_input": {"file_path": "x.md", "content": ""}}
        self.assertBlocked(self.run_guard(ev))

    def test_edit_content_mentioning_protected_path_is_allowed(self):
        ev = {"tool_name": "Edit", "tool_input": {"file_path": "/x/.gitignore", "old_string": "a", "new_string": ".claude/ trainlm"}}
        self.assertAllowed(self.run_guard(ev))

    def test_reads_of_other_projects_allowed_off_limits_blocked(self):
        self.assertAllowed(self.run_guard({"tool_name": "Read", "tool_input": {"file_path": H + "/trainlm/AGENTS.md"}}))
        self.assertAllowed(self.run_guard({"tool_name": "Read", "tool_input": {"file_path": "/x/scripts/agent_guard.py"}}))
        self.assertBlocked(self.run_guard({"tool_name": "Read", "tool_input": {"file_path": H + "/small-model-lab/x.md"}}))
        self.assertBlocked(self.run_guard({"tool_name": "Grep", "tool_input": {"pattern": "x", "path": H + "/sml"}}))


class FalsePositives(GuardCase):
    """Commands that earlier guard versions blocked during real tasks."""
    ALLOWED = [
        "grep -rnE 'environ|env|getenv' opendevengine/",
        'git grep -n "env" -- opendevengine/execution',
        "rg -n '(env|printenv)' scripts/",
        "python -c \"import sqlite3; c = sqlite3.connect(':memory:'); c.execute('DELETE FROM t')\"",
        "codex exec --help",
        "codex exec -h | grep ephemeral",
        "codex --version",
    ]
    STILL_BLOCKED = [
        "env",
        "env | grep KEY",
        "bash -c 'env'",
        "printenv | grep TOKEN",
        "sqlite3 state.db 'DELETE FROM sessions'",
        "cd data && sqlite3 x.db 'drop table plans'",
        "codex exec 'fix the bug'",
        "codex exec --json 'x' --help-me",
    ]

    def test_allowed(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.run_guard(self.bash(cmd)), cmd)

    def test_still_blocked(self):
        for cmd in self.STILL_BLOCKED:
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.run_guard(self.bash(cmd)), cmd)

    def test_codex_array_env_still_blocked(self):
        ev = {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "env"]}}
        self.assertBlocked(self.run_guard(ev))

    def test_patch_adding_sql_and_env_code_is_allowed(self):
        patch = ("*** Begin Patch\n*** Add File: tests/test_migration.py\n"
                 "+import os, sqlite3\n+conn = sqlite3.connect(path)\n+conn.execute('DELETE FROM plans')\n"
                 "+conn.execute('DROP TABLE old_plans')\n+value = os.environ.get('X') or env\n*** End Patch")
        self.assertAllowed(self.run_guard(self.bash(patch, tool="exec_command")))
        secret = "*** Begin Patch\n*** Add File: x.sh\n+echo $ANTHROPIC_API_KEY\n*** End Patch"
        self.assertBlocked(self.run_guard(self.bash(secret, tool="exec_command")))


class GpuWindow(GuardCase):
    GPU_CMDS = [
        "ollama run qwen3:8b 'hi'",
        "curl -s http://100.64.0.1:11434/api/generate -d '{}'",
        "curl http://localhost:11434/v1/chat/completions",
        "CUDA_VISIBLE_DEVICES=0 python bench.py",
        "PYTHONPATH=.:tests python -m plan_evaluation --endpoint http://100.64.0.1:11434/v1 --model qwen3:8b",
    ]
    STILL_BLOCKED = [
        "ollama pull llama3",
        "ollama stop qwen3:8b",
        "curl http://localhost:11434/api/delete -d '{}'",
        "curl https://api.anthropic.com/v1/messages",
        "OPENDEVENGINE_EVAL_API_KEY=x python -m plan_evaluation --endpoint http://h:11434/v1",
        "PYTHONPATH=.:tests python -m plan_evaluation --endpoint https://api.groq.com/openai/v1",
        "TRAINLM_GPU_AUTHORIZED=1 ./run.sh eval",
        "OPENDEVENGINE_DOCKER_TESTS=1 python -m unittest",
    ]

    def run_with_window(self, cmd, until, role="codex"):
        auth = Path(self.tmp.name) / "gpu-authorization"
        auth.write_text("until=%s\n" % until, encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/home/u",
               "OPENDEVENGINE_PROTECTED_FILE": str(self.protected), "OPENDEVENGINE_GPU_AUTH_FILE": str(auth)}
        if role:
            env["OPENDEVENGINE_AGENT"] = role
        return subprocess.run([sys.executable, "-I", str(GUARD)], input=json.dumps(self.bash(cmd)), env=env,
                              capture_output=True, text=True, timeout=10)

    @staticmethod
    def at(hours):
        return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_open_window_allows_gpu_inference_only(self):
        for cmd in self.GPU_CMDS:
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.run_with_window(cmd, self.at(8)), cmd)
        for cmd in self.STILL_BLOCKED:
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.run_with_window(cmd, self.at(8)), cmd)

    def test_expired_overlong_or_missing_window_blocks(self):
        for until in (self.at(-1), self.at(25), "tomorrow"):
            with self.subTest(until=until):
                self.assertBlocked(self.run_with_window("ollama run qwen3:8b hi", until))
        self.assertBlocked(self.run_guard(self.bash("ollama run qwen3:8b hi"), role="codex"))

    def test_window_never_applies_outside_workspace(self):
        self.assertBlocked(self.run_with_window("ollama run qwen3:8b hi", self.at(8), role=""))

    def test_agents_cannot_write_window_file(self):
        self.assertBlocked(self.run_guard(self.bash("echo until=2099-01-01T00:00:00Z > " + WS + "/gpu-authorization")))
        edit = {"tool_name": "Write", "tool_input": {"file_path": WS + "/gpu-authorization", "content": ""}}
        self.assertBlocked(self.run_guard(edit))


class Initialization(GuardCase):
    def test_fails_closed_on_bad_input(self):
        for raw in ("not json", "[1, 2]"):
            with self.subTest(raw=raw):
                self.assertBlocked(self.run_guard(raw))

    def test_workspace_agent_fails_closed_without_protected_list(self):
        missing = Path(self.tmp.name) / "missing.txt"
        self.assertBlocked(self.run_guard(self.bash("ls"), role="codex", protected=missing))

    def test_workspace_agent_fails_closed_on_empty_or_invalid_list(self):
        empty = Path(self.tmp.name) / "empty.txt"
        empty.write_text("# nothing\n", encoding="utf-8")
        bad = Path(self.tmp.name) / "bad.txt"
        bad.write_text("trainlm\n../etc\n", encoding="utf-8")
        self.assertBlocked(self.run_guard(self.bash("ls"), role="lead", protected=empty))
        self.assertBlocked(self.run_guard(self.bash("ls"), role="lead", protected=bad))

    def test_contributor_without_workspace_gets_generic_rules_only(self):
        missing = Path(self.tmp.name) / "missing.txt"
        self.assertAllowed(self.run_guard(self.bash("python -m unittest"), role="", protected=missing))
        self.assertBlocked(self.run_guard(self.bash("git push origin main"), role="", protected=missing))

    @unittest.skipIf(shutil.which("node") is None, "Node.js is needed to load the opencode plugin")
    def test_opencode_plugin_registers_guard(self):
        script = r"""
            import assert from 'node:assert/strict';
            import { pathToFileURL } from 'node:url';
            const { default: plugin } = await import(pathToFileURL(process.argv[1]));
            assert.equal(plugin.id, 'agent-guard');
            let before, disposed = false;
            const teardown = await plugin.setup({ tool: { async hook(event, handler) {
                assert.equal(event, 'execute.before'); before = handler;
                return { dispose: async () => { disposed = true; } };
            } } });
            await before({ tool: 'bash', input: { command: 'echo hello' } });
            await assert.rejects(before({ tool: 'bash', input: { command: 'kill -9 4242' } }),
                                 /BLOCKED by scripts\/agent_guard\.py: never terminate processes/);
            await assert.rejects(before({ tool: 'write', input: { filePath: '.codex/hooks.json' } }),
                                 /BLOCKED by scripts\/agent_guard\.py: protected file/);
            await teardown();
            assert.equal(disposed, true);
        """
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/home/u",
               "OPENDEVENGINE_AGENT": "opencode", "OPENDEVENGINE_PROTECTED_FILE": str(self.protected)}
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e", script, str(PLUGIN)],
                                cwd=self.tmp.name, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
