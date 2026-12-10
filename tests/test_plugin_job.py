"""`job` plugin: discovery, cron validation, deterministic integrity/run-check generation;
Docker-gated detection on the fixture."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from qap.config import ProjectConfig, Settings
from qap.models import BugHypothesis
from qap.plugins.base import RunContext
from qap.plugins.job import JobPlugin, parse_cron, parse_dags, valid_cron
from qap.workspace import write_files
from tests.conftest import ROOT, git_init_repo
from tests.fakes.llm import FakeLLM

FIXTURE = ROOT / "fixtures" / "buggy-sample-job"
SEEDS = ROOT / "fixtures" / "seeds" / "buggy-sample-job"
RECORDING = ROOT / "tests" / "fakes" / "recordings" / "job_phase4.json"
SETTINGS = Settings(database_url="postgresql://unused")


def _project(repo: Path) -> ProjectConfig:
    return ProjectConfig.load(repo / "qap.yaml")


def _ctx(project: ProjectConfig, sandbox=None, llm=None) -> RunContext:
    return RunContext(project=project, run_id=None, run_dir=None, sandbox=sandbox, llm=llm)


HYP = BugHypothesis(id="H-001", feature_id=None, title="previous_day fails on the first day of a month",
                    rationale="date(y, m, d-1) with d=1", category="edge_case", priority="P1", risk="low",
                    test_strategy="call previous_day(date(2026, 3, 1))")


# ---------------------------------------------------------------------- unit (no Docker)


@pytest.mark.parametrize("s,ok", [("15 2 * * *", True), ("*/5 * * * *", True), ("0 0 1-15 jan,feb mon-fri", True),
                                  ("@daily", True), ("60 * * * *", False), ("* * *", False), ("0 25 * * *", False),
                                  ("*/x * * * *", False), ("@sometimes", False)])
def test_valid_cron(s, ok):
    assert valid_cron(s) is ok


def test_parse_cron_skips_env_and_comments():
    entries = parse_cron("SHELL=/bin/bash\n# c\n\n15 2 * * * python jobs/a.py --x 1\n@hourly ./run.sh\n", "crontab")
    assert [(e.schedule, e.command) for e in entries] == [("15 2 * * *", "python jobs/a.py --x 1"),
                                                          ("@hourly", "./run.sh")]
    assert entries[0].script() == ("jobs/a.py", "--x 1")


def test_parse_dags_with_and_decorator_styles():
    dags = parse_dags((FIXTURE / "dags" / "sales_dag.py").read_text(), "dags/sales_dag.py")
    assert [(d.dag_id, d.schedule, d.task_ids, d.callables) for d in dags] == [
        ("daily_sales", "15 2 * * *", ["aggregate", "notify"], ["run_for_today", "print"])]
    src = "from airflow.decorators import dag, task\n@dag(schedule='@daily')\ndef etl():\n  @task\n  def load(): ...\n"
    d = parse_dags(src, "x.py")[0]
    assert (d.dag_id, d.schedule, d.task_ids) == ("etl", "@daily", ["load"])


def test_detect_and_entry_points():
    p = JobPlugin()
    project = _project(FIXTURE)
    assert p.detect(project)
    eps = {e.name: e.kind for e in p.entry_points(_ctx(project))}
    assert eps["daily_sales"] == "job"
    assert eps["15 2 * * * python jobs/daily_sales.py --data-dir /data/sales --out /data/reports"] == "job"
    assert eps["jobs.daily_sales.run_for_today"] == "function"  # DAG task callable
    assert eps["jobs.daily_sales.previous_day"] == "function"  # public function in a cron-run script


def test_generated_deterministic_tests():
    p = JobPlugin()
    ctx = _ctx(_project(FIXTURE))
    integ = p.integrity_tests(ctx)
    assert [t.path for t in integ] == ["tests/qap/test_qap_job_integrity.py"]
    assert integ[0].content == p.integrity_tests(ctx)[0].content
    compile(integ[0].content, "integrity.py", "exec")
    runs = p.run_checks(ctx)
    assert [t.path for t in runs] == ["tests/qap/test_qap_run_daily_sales.py"]
    compile(runs[0].content, "run.py", "exec")
    assert "2026-03-01.json" in runs[0].content and "{fixture}/data" in runs[0].content


def _run_locally(repo: Path, tests) -> subprocess.CompletedProcess:
    write_files(repo, {t.path: t.content for t in tests})
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *[t.path for t in tests]],
                          cwd=repo, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(repo)})


def test_integrity_passes_on_fixture_and_catches_broken_dags(tmp_path):
    import shutil

    repo = tmp_path / "jobs"
    shutil.copytree(FIXTURE, repo)
    p = JobPlugin()
    tests = p.integrity_tests(_ctx(_project(repo)))
    ok = _run_locally(repo, tests)
    assert ok.returncode == 0, ok.stdout + ok.stderr  # airflow is not installed: stub path exercised

    (repo / "dags" / "broken_dag.py").write_text(
        "from airflow import DAG\nfrom airflow.operators.empty import EmptyOperator\nimport does_not_exist\n"
        "with DAG('daily_sales', schedule='61 * * * *') as d:\n"
        "    a = EmptyOperator(task_id='a')\n    b = EmptyOperator(task_id='a')\n    a >> b >> a\n")
    (repo / "jobs" / "crontab").write_text("0 3 * * * python jobs/missing.py\n")
    tests = p.integrity_tests(_ctx(_project(repo)))
    bad = _run_locally(repo, tests)
    out = bad.stdout
    assert bad.returncode == 1, out
    assert "does_not_exist" in out  # import error (not the airflow import) surfaces
    assert "dag_id 'daily_sales' defined in both" in out
    assert "duplicate task_id" in out
    assert "invalid schedule '61 * * * *'" in out
    assert "jobs/missing.py not in repo" in out


# ---------------------------------------------------------------------- Docker (QAP_E2E=1)


@pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (needs Docker)")
def test_job_fixture_bugs_detected_in_docker_and_fixed_by_patches(tmp_path):
    from qap.sandbox import DockerSandbox, ProjectSandbox

    repo = git_init_repo(FIXTURE, tmp_path / "jobs")
    project = _project(repo)
    p = JobPlugin()
    sb = ProjectSandbox(DockerSandbox("qap-sandbox:latest"), p.sandbox_profile(project, SETTINGS), key="test-job")
    ctx = _ctx(project, sandbox=sb, llm=FakeLLM.from_file(RECORDING))
    tests = p.integrity_tests(ctx) + p.run_checks(ctx) + p.generate_tests(ctx, [HYP])

    results = {r.test.path: r for r in p.run_tests(ctx, tests, repair=False)}
    status = {k: ("FAIL" if r.failed else p.classify_failure(r.exit_code, r.output)) for k, r in results.items()}
    print(status)
    assert status["tests/qap/test_qap_job_integrity.py"] == "pass"  # control: DAG/cron are well-formed
    assert results["tests/qap/test_qap_run_daily_sales.py"].failed  # run check: crashes on 2026-03-01
    assert "day is out of range" in results["tests/qap/test_qap_run_daily_sales.py"].output
    llm_test = next(k for k in results if k.startswith("tests/qap/test_h_001_"))
    assert results[llm_test].failed and "1 passed" in results[llm_test].output  # month boundary; mid-month passes

    for patch in sorted((SEEDS / "patches").glob("*.diff")):
        subprocess.run(["git", "-C", str(repo), "apply", str(patch)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix"],
                   check=True)
    fixed = p.run_tests(ctx, tests, repair=False)
    assert all(p.classify_failure(r.exit_code, r.output) == "pass" for r in fixed), \
        {r.test.path: r.output[-800:] for r in fixed if r.exit_code}
