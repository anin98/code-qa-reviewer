"""Scripted executor: applies a pre-written patch per bug inside the sandbox.

For the pipeline's own e2e tests and for replaying a known fix. It is not a
coding agent. Options: `patch_dir` with one `<BUG-ID>.diff` per bug.
"""

from __future__ import annotations

from pathlib import Path

from qap.executors.base import AgentRun


class ScriptedExecutor:
    name = "scripted"

    def __init__(self, patch_dir: str):
        self.patch_dir = Path(patch_dir)

    def run(self, *, spec_text, bug_id, workdir, sandbox, attempt, feedback, timeout_s) -> AgentRun:
        patch = self.patch_dir / f"{bug_id}.diff"
        if not patch.exists():
            return AgentRun(1, f"[scripted] no patch for {bug_id} in {self.patch_dir}")
        # Mount the single patch file's directory and apply by name.
        res = sandbox.run(f"git apply --whitespace=nowarn /qap/{patch.name}", workdir,
                          timeout_s=timeout_s, mounts={patch.parent: "/qap"})
        return AgentRun(res.exit_code, res.output)
