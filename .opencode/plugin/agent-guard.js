// opencode plugin: run scripts/agent_guard.py before every tool call, the same
// guard Claude Code and Codex use as a PreToolUse hook. Throwing blocks the call.
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

export default {
  id: "agent-guard",
  async setup({ tool }) {
    const guard = fileURLToPath(new URL("../../scripts/agent_guard.py", import.meta.url));
    const registration = await tool.hook("execute.before", async ({ tool: toolName, input }) => {
      const event = JSON.stringify({
        hook_event_name: "PreToolUse",
        tool_name: toolName,
        tool_input: input ?? {},
      });
      const r = spawnSync("python3", ["-I", guard], { input: event, encoding: "utf8", timeout: 10000 });
      if (r.status !== 0) {
        throw new Error((r.stderr || "BLOCKED by scripts/agent_guard.py (guard failed; fail closed)").trim());
      }
    });
    return () => registration.dispose();
  },
};
