"""Executor interface: something that edits a workspace to carry out an Agentic MD spec.

An executor only changes files in the workspace. It never runs git push, never
opens PRs and gets no git credentials; stage 11 (qap.graph.nodes.execute) owns
branches, checks, commits, pushes and PRs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from qap.sandbox import Sandbox


@dataclass
class AgentRun:
    exit_code: int
    log: str


class Executor(Protocol):
    name: str

    def run(self, *, spec_text: str, bug_id: str, workdir: Path, sandbox: Sandbox, attempt: int,
            feedback: str | None, timeout_s: int) -> AgentRun: ...


AGENT_INSTRUCTIONS = """You are working in /workspace, a git checkout on branch {branch}.
Carry out the spec below. Rules:
- Edit files only. Do NOT run git commit, git push, git checkout or create branches; the pipeline handles git.
- Do NOT modify or weaken the reproduction test or any existing assertion.
- Run the reproduction command and the full suite before you finish.
{feedback}
---------------------------------------------------------------- SPEC
{spec}
"""


def agent_prompt(spec_text: str, branch: str, feedback: str | None) -> str:
    fb = f"\nA previous attempt did not pass the checks:\n{feedback}\n" if feedback else ""
    return AGENT_INSTRUCTIONS.format(branch=branch, feedback=fb, spec=spec_text)


def env_allowlist(mapping: dict[str, str]) -> dict[str, str]:
    """{container_var: host_var} -> values present on the host. Nothing else crosses into the sandbox."""
    return {k: os.environ[v] for k, v in mapping.items() if os.environ.get(v)}


def build_executor(name: str, options: dict[str, Any]) -> Executor:
    if name == "claude_code":
        from qap.executors.claude_code import ClaudeCodeExecutor

        return ClaudeCodeExecutor(**options)
    if name == "openhands":
        from qap.executors.openhands import OpenHandsExecutor

        return OpenHandsExecutor(**options)
    if name == "scripted":
        from qap.executors.scripted import ScriptedExecutor

        return ScriptedExecutor(**options)
    raise ValueError(f"unknown executor {name!r}")
