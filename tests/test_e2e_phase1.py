"""Phase 1 acceptance (spec §9) against fixtures/buggy-sample-python:

  import one seeded bug → run → (process exits, paused at G4) → new process approves
  → PR is created → the reproduction test passes on the PR branch.

Runs the real `qap` CLI in separate processes against Postgres (PostgresSaver) and
the Docker sandbox. Enable with QAP_E2E=1. By default stage 9 uses recorded LLM
responses and stage 11 the scripted executor; QAP_E2E_REAL_LLM=1 switches to the
real LLM (LLM_* env) and the claude_code executor (QAP_EXECUTOR_* env).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import ROOT, SEEDS

pytestmark = [pytest.mark.e2e,
              pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (needs Postgres + Docker)")]

REAL = os.environ.get("QAP_E2E_REAL_LLM") == "1"
REPRO = "tests/qap/test_split_amount_sums.py"


def qap(args: list[str], env: dict, cwd: Path) -> subprocess.CompletedProcess:
    p = subprocess.run([sys.executable, "-m", "qap.cli", *args], cwd=cwd, env=env, capture_output=True, text=True,
                       timeout=3600)
    print(f"$ qap {' '.join(args)}\n{p.stdout}{p.stderr}")
    return p


@pytest.fixture
def cli_env(db_url, target_repo):
    env = {k: v for k, v in os.environ.items() if k not in ("QAP_SANDBOX", "QAP_ALLOW_UNSAFE_LOCAL_SANDBOX")}
    env.update({"DATABASE_URL": db_url, "QAP_RUNS_DIR": str(target_repo["tmp"] / "runs"),
                "QAP_DATA_DIR": str(target_repo["tmp"] / ".qap"), "PYTHONPATH": str(ROOT)})
    if not REAL:
        env["QAP_LLM_FAKE"] = str(ROOT / "tests" / "fakes" / "recordings" / "phase1.json")
    return env


def docker_run(cmd: str, workdir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "run", "--rm", "--network", "none", "-v", f"{workdir}:/workspace", "-w",
                           "/workspace", "qap-sandbox:latest", "bash", "-lc", cmd], capture_output=True, text=True)


def test_phase1_acceptance(cli_env, target_repo, tmp_path):
    cfg, remote = target_repo["config"], target_repo["remote"]
    cwd = tmp_path

    assert qap(["init"], cli_env, cwd).returncode == 0

    # A passing test must be refused (evidence over opinion).
    ok_test = tmp_path / "test_ok.py"
    ok_test.write_text("def test_ok():\n    assert True\n")
    p = qap(["import-bug", "-c", str(cfg), "--title", "not a bug", "--test-file", str(ok_test)], cli_env, cwd)
    assert p.returncode == 1 and "Not added to VLOB" in p.stderr

    # 1. import the seeded bug
    p = qap(["import-bug", "-c", str(cfg), "--title", "split_amount drops the remainder", "--severity", "high",
             "--test-file", str(SEEDS / "test_split_amount_sums.py"), "--dest", REPRO,
             "--root-cause", "src/minishop/money.py: split_amount never distributes cents % parts",
             "--description", "split_amount(10000, 3) returns [3333, 3333, 3333] (sum 9999); "
                              "expected [3334, 3333, 3333].",
             "--origin", "BR-001"], cli_env, cwd)
    assert p.returncode == 0, p.stderr
    assert "BUG-001 added to VLOB" in p.stdout

    # 2. run → pauses at G4; the process exits
    p = qap(["run", "-c", str(cfg), "--lane", "fix"], cli_env, cwd)
    assert p.returncode == 0, p.stderr
    run_id = re.search(r"Run (\S+) is waiting at gate G4", p.stdout).group(1)

    # 3. a *new* process sees the paused run (state came from Postgres, not memory)
    p = qap(["status", run_id], cli_env, cwd)
    assert "waiting:G4" in p.stdout
    solutions_md = Path(cli_env["QAP_RUNS_DIR"]) / run_id / "09_solutions.md"
    assert "### [x] BUG-001-S1" in solutions_md.read_text()

    # Wrong gate is refused, state unchanged
    assert qap(["review", run_id, "G5", "--approve"], cli_env, cwd).returncode == 1

    # 4. approve G4 in yet another process → spec → executor → PR → paused at G5
    p = qap(["review", run_id, "G4", "--approve", "--reviewer", "e2e"], cli_env, cwd)
    assert p.returncode == 0, p.stderr
    assert f"Run {run_id} is waiting at gate G5" in p.stdout

    spec = Path(cli_env["QAP_RUNS_DIR"]) / run_id / "specs" / "BUG-001.md"
    assert spec.exists() and "# Fix BUG-001: split_amount drops the remainder" in spec.read_text()

    # PR was created (local forge record) for branch qap/BUG-001 against main
    pr_files = sorted((remote.parent / (remote.name + ".prs")).glob("*.json"))
    assert len(pr_files) == 1
    pr = json.loads(pr_files[0].read_text())
    assert pr["branch"] == "qap/BUG-001" and pr["base"] == "main" and pr["state"] == "open"
    assert pr["title"] == "fix: BUG-001 split_amount drops the remainder"
    assert "Agentic MD spec" in pr["body"] and "Needs human attention" not in pr["body"]

    # base branch untouched; branch has test commit + fix commit
    heads = subprocess.run(["git", "--git-dir", str(remote), "branch", "--list"], capture_output=True,
                           text=True).stdout
    assert "qap/BUG-001" in heads
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "--format=%s", "main..qap/BUG-001"],
                         capture_output=True, text=True).stdout.splitlines()
    assert log == ["fix: BUG-001 split_amount drops the remainder", "test: add failing reproduction for BUG-001"]
    main_log = subprocess.run(["git", "--git-dir", str(remote), "log", "--format=%s", "main"], capture_output=True,
                              text=True).stdout.splitlines()
    assert main_log == ["initial"]

    # 5. the reproduction test passes on the branch, and fails on main (checked in a fresh clone, in Docker)
    check = tmp_path / "check"
    subprocess.run(["git", "clone", "-q", "--branch", "qap/BUG-001", str(remote), str(check)], check=True)
    on_branch = docker_run(f"python -m pytest -q -p no:cacheprovider {REPRO} && python -m pytest -q -p no:cacheprovider",
                           check)
    assert on_branch.returncode == 0, on_branch.stdout + on_branch.stderr
    subprocess.run(["git", "-C", str(check), "checkout", "-q", "main"], check=True)
    subprocess.run(["git", "-C", str(check), "checkout", "-q", "qap/BUG-001", "--", REPRO], check=True)
    on_main = docker_run(f"python -m pytest -q -p no:cacheprovider {REPRO}", check)
    assert on_main.returncode == 1

    # 6. G5 approve closes out the run
    p = qap(["review", run_id, "G5", "--approve"], cli_env, cwd)
    assert p.returncode == 0 and f"Run {run_id} finished" in p.stdout
    p = qap(["status", run_id], cli_env, cwd)
    assert "BUG-001 [fixed]" in p.stdout and "prs_opened=1" in p.stdout
