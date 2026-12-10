"""Phase 2 acceptance through the CLI, Docker sandbox and PostgresSaver (QAP_E2E=1)."""

from __future__ import annotations

import os
import re

import pytest

from tests.conftest import ROOT
from tests.test_e2e_phase1 import qap

pytestmark = [pytest.mark.e2e,
              pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (needs Postgres + Docker)")]


@pytest.fixture
def cli_env(db_url, target_repo):
    env = {k: v for k, v in os.environ.items() if k not in ("QAP_SANDBOX", "QAP_ALLOW_UNSAFE_LOCAL_SANDBOX")}
    env.update({"DATABASE_URL": db_url, "QAP_RUNS_DIR": str(target_repo["tmp"] / "runs"),
                "QAP_DATA_DIR": str(target_repo["tmp"] / ".qap"), "PYTHONPATH": str(ROOT)})
    if os.environ.get("QAP_E2E_REAL_LLM") != "1":
        env["QAP_LLM_FAKE"] = str(ROOT / "tests" / "fakes" / "recordings" / "phase2.json")
    return env


def test_phase2_acceptance_cli(cli_env, target_repo, tmp_path):
    cfg = target_repo["config"]
    p = qap(["run", "-c", str(cfg), "--lane", "right"], cli_env, tmp_path)
    assert p.returncode == 0, p.stderr
    run_id = re.search(r"Run (\S+) is waiting at gate G3", p.stdout).group(1)
    assert "Pending: BR-001, BR-002, BR-003, BR-004" in p.stdout
    p = qap(["review", run_id, "G3", "--approve"], cli_env, tmp_path)
    assert p.returncode == 0 and f"Run {run_id} is waiting at gate G4" in p.stdout, p.stdout + p.stderr
    p = qap(["status", run_id], cli_env, tmp_path)
    vlob = re.findall(r"(BUG-\d+) \[(\w[\w-]*)\] (\w+): (.+)", p.stdout)
    assert len(vlob) == 3, p.stdout
    assert "validated=3" in p.stdout and "merged_duplicates=1" in p.stdout
    validation = (tmp_path / "runs" / run_id / "07_validation.md").read_text()
    assert re.search(r"CR-BR-004 \| BR-004 \| merged \| BUG-\d+", validation)
    repro = (tmp_path / "runs" / run_id / "06_repro.md").read_text()
    assert "**BR-005** (not_a_bug)" in repro and "Lowercasing is intentional" in repro
