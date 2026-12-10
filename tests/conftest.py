from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "buggy-sample-python"
SEEDS = ROOT / "fixtures" / "seeds" / "buggy-sample-python"
TEST_DB = os.environ.get("QAP_TEST_DATABASE_URL", "postgresql://localhost/qap_test")


def _pg_ok(url: str) -> bool:
    try:
        import psycopg

        psycopg.connect(url, connect_timeout=3).close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def db_url() -> str:
    if not _pg_ok(TEST_DB):
        pytest.skip(f"Postgres not reachable at {TEST_DB}")
    return TEST_DB


@pytest.fixture
def store(db_url):
    from qap.store import Store

    s = Store(db_url)
    s.setup()
    yield s
    s.close()


def git_init_repo(src: Path, dest: Path) -> Path:
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-qm", "initial"]):
        subprocess.run(cmd, cwd=dest, check=True, env=env)
    return dest


@pytest.fixture
def target_repo(tmp_path) -> dict:
    """A fresh git copy of the fixture + a bare 'origin' for the local forge + qap.yaml."""
    repo = git_init_repo(FIXTURE, tmp_path / "minishop")
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", str(remote), "main"], check=True)
    patches = tmp_path / "patches"
    patches.mkdir()
    shutil.copy(SEEDS / "patches" / "split-remainder.diff", patches / "BUG-001.diff")
    project = f"fixture-{uuid.uuid4().hex[:8]}"
    cfg = repo / "qap.yaml"
    cfg.write_text(
        f"project: {project}\n"
        "repo_path: .\n"
        "base_branch: main\n"
        "plugins: [python]\n"
        "bug_sources: [{type: file, path: reports/*.md}]\n"
        "suite_command: python -m pytest -q -p no:cacheprovider\n"
        + (f"executor: scripted\nexecutor_options: {{patch_dir: {patches}}}\n"
           if os.environ.get("QAP_E2E_REAL_LLM") != "1" else "executor: claude_code\n")
        + f"forge: {{type: local, remote: {remote}}}\n"
    )
    return {"repo": repo, "remote": remote, "config": cfg, "project": project, "tmp": tmp_path}
