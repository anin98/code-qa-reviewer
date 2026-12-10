"""Confirm that a reproduction test fails deterministically on the current code.

This is the "evidence over opinion" gate: nothing enters the VLOB without it.
Phase 2 adds dedupe (failure signatures) and severity assignment alongside.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from qap.models import Evidence
from qap.sandbox import Sandbox, trim
from qap.workspace import copy_tree_snapshot, write_files


class NotReproduced(Exception):
    """The test did not fail deterministically, or failed for the wrong reason."""


def verify_failure(*, sandbox: Sandbox, plugin, repo_path: Path, files: dict[str, str], test_path: str,
                   test_command: str, runs: int, setup: str | None, network: bool, timeout_s: int) -> Evidence:
    with tempfile.TemporaryDirectory(prefix="qap-verify-") as tmp:
        ws = copy_tree_snapshot(repo_path, Path(tmp) / "ws")
        write_files(ws, files)
        outputs: list[str] = []
        for i in range(runs):
            res = sandbox.run(test_command, ws, network=network, timeout_s=timeout_s, setup=setup)
            verdict = plugin.classify_failure(res.exit_code, res.output)
            if verdict == "pass":
                raise NotReproduced(
                    f"run {i + 1}/{runs} passed — the test does not fail on current code"
                    + (" (flaky)" if i else "") + f"\n{trim(res.output, 1500)}")
            if verdict == "error":
                raise NotReproduced(
                    f"run {i + 1}/{runs} errored (exit {res.exit_code}) instead of failing an assertion; "
                    f"fix the test or its environment\n{trim(res.output, 1500)}")
            outputs.append(res.output)
    return Evidence(test_path=test_path, test_command=test_command, fails_on_current=True,
                    failure_output=trim(outputs[0]), artifacts=[], flaky_check_runs=runs)
