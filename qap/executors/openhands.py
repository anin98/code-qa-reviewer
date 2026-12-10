"""OpenHands headless adapter (alternative executor). Not exercised by the phase 1
acceptance check; see docs/DECISIONS.md.

Runs the OpenHands headless entry point inside the configured image with the
workspace mounted. `image` must contain OpenHands; the default sandbox image doesn't.
"""

from __future__ import annotations

import shlex
import tempfile
from pathlib import Path

from qap.executors.base import AgentRun, agent_prompt, env_allowlist
from qap.sandbox import DockerSandbox

ENV_MAP = {"LLM_API_KEY": "QAP_EXECUTOR_LLM_API_KEY", "LLM_MODEL": "QAP_EXECUTOR_LLM_MODEL",
           "LLM_BASE_URL": "QAP_EXECUTOR_LLM_BASE_URL"}


class OpenHandsExecutor:
    name = "openhands"

    def __init__(self, image: str = "docker.all-hands.dev/all-hands-ai/openhands:latest", max_iterations: int = 50):
        self.image = image
        self.max_iterations = max_iterations

    def run(self, *, spec_text, bug_id, workdir, sandbox, attempt, feedback, timeout_s) -> AgentRun:
        env = env_allowlist(ENV_MAP)
        env.update({"RUNTIME": "local", "SANDBOX_VOLUMES": "/workspace:/workspace:rw"})
        oh = DockerSandbox(self.image)
        with tempfile.TemporaryDirectory(prefix="qap-agent-") as tmp:
            (Path(tmp) / "prompt.md").write_text(agent_prompt(spec_text, f"qap/{bug_id}", feedback))
            cmd = ("python -m openhands.core.main -f /qap/prompt.md -i "
                   + shlex.quote(str(self.max_iterations)))
            res = oh.run(cmd, workdir, env=env, network=True, timeout_s=timeout_s, mounts={Path(tmp): "/qap"})
        return AgentRun(res.exit_code, res.output)
