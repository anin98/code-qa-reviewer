"""Claude Code headless (`claude -p`) running inside the Docker sandbox.

Credentials passed into the container: only the LLM key/base URL for the agent
(QAP_EXECUTOR_* on the host → ANTHROPIC_* in the container). No git token.
"""

from __future__ import annotations

import shlex
import tempfile
from pathlib import Path

from qap.executors.base import AgentRun, agent_prompt, env_allowlist

ENV_MAP = {
    "ANTHROPIC_API_KEY": "QAP_EXECUTOR_ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL": "QAP_EXECUTOR_ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN": "QAP_EXECUTOR_CLAUDE_CODE_OAUTH_TOKEN",
}


class ClaudeCodeExecutor:
    name = "claude_code"

    def __init__(self, model: str | None = None, max_turns: int = 80, extra_args: list[str] | None = None):
        import os

        self.model = model or os.environ.get("QAP_EXECUTOR_MODEL") or None
        self.max_turns = max_turns
        self.extra_args = extra_args or []

    def run(self, *, spec_text, bug_id, workdir, sandbox, attempt, feedback, timeout_s) -> AgentRun:
        env = env_allowlist(ENV_MAP)
        if not env.get("ANTHROPIC_API_KEY") and not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
            return AgentRun(2, "[qap] no executor credentials: set QAP_EXECUTOR_ANTHROPIC_API_KEY "
                               "(or QAP_EXECUTOR_CLAUDE_CODE_OAUTH_TOKEN)")
        branch = f"qap/{bug_id}"
        with tempfile.TemporaryDirectory(prefix="qap-agent-") as tmp:
            (Path(tmp) / "prompt.md").write_text(agent_prompt(spec_text, branch, feedback))
            args = ["claude", "-p", '"$(cat /qap/prompt.md)"', "--output-format", "json",
                    "--dangerously-skip-permissions", "--max-turns", str(self.max_turns)]
            if self.model:
                args += ["--model", shlex.quote(self.model)]
            args += [shlex.quote(a) for a in self.extra_args]
            res = sandbox.run(" ".join(args), workdir, env=env, network=True, timeout_s=timeout_s,
                              mounts={Path(tmp): "/qap"})
        return AgentRun(res.exit_code, res.output)
