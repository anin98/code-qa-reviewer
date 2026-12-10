"""node plugin: Vitest in the sandbox, alias + JSX-in-.js support, failure classification."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from qap.config import ProjectConfig, Settings
from qap.plugins.node import CONFIG_PATH, NodePlugin
from tests.conftest import ROOT, git_init_repo

FIXTURE = ROOT / "fixtures" / "buggy-sample-node"
SEEDS = ROOT / "fixtures" / "seeds" / "buggy-sample-node"

VITEST_FAIL = """ FAIL  tests/qap/weather.test.js > weather helpers > rounds Fahrenheit to one decimal
AssertionError: expected 98 to be 98.1 // Object.is equality
 Test Files  1 failed (1)
      Tests  1 failed | 1 passed (2)
"""
VITEST_LOAD_ERR = """ FAIL  tests/qap/x.test.js [ tests/qap/x.test.js ]
Error: Failed to resolve import "@/utils/nope" from "tests/qap/x.test.js". Does the file exist?
 Test Files  1 failed (1)
      Tests  no tests
"""


@pytest.fixture
def project(tmp_path) -> ProjectConfig:
    repo = git_init_repo(FIXTURE, tmp_path / "repo")
    return ProjectConfig.load(repo / "qap.yaml")


def test_aliases_and_support_files(project):
    p = NodePlugin()
    assert p.aliases(project) == {"@/": ""}
    cfg = p.support_files(project)[CONFIG_PATH]
    assert "find: /^@\\//" in cfg and "loader: 'jsx'" in cfg
    assert p.conventions(project).file_suffix == ".test.js"
    assert p.test_command(project, "tests/qap/a.test.js").endswith("tests/qap/a.test.js")
    assert p.default_suite_command(project).startswith("npx vitest run")


def test_classify():
    p = NodePlugin()
    assert p.classify_failure(0, " Tests  2 passed (2)") == "pass"
    assert p.classify_failure(1, VITEST_FAIL) == "fail"
    assert p.classify_failure(1, VITEST_LOAD_ERR) == "error"
    assert p.classify_failure(1, "No test files found, exiting with code 1") == "error"


def test_entry_points_skip_components(project):
    from qap.plugins.base import RunContext

    ctx = RunContext(project=project, run_id=None, run_dir=None, sandbox=None)
    names = {e.name for e in NodePlugin().entry_points(ctx)}
    assert "utils/weather.celsiusToFahrenheit" in names and "utils/alerts.sortAlerts" in names


def test_private_registry_profile(project, monkeypatch):
    project.node = {"registries": {"@metstudio": "https://npm.pkg.github.com/"}, "token_env": "QAP_NPM_TOKEN"}
    prof = NodePlugin().sandbox_profile(project, Settings(database_url="x"))
    assert "@metstudio:registry=https://npm.pkg.github.com/" in prof.prepare
    assert "//npm.pkg.github.com/:_authToken=$(cat /run/secrets/npm_token)" in prof.prepare
    assert "rm -f .npmrc" in prof.prepare
    assert prof.secret_files == {"/run/secrets/npm_token": "QAP_NPM_TOKEN"}
    assert "QAP_NPM_TOKEN" not in prof.env  # never an env var: `docker commit` would bake it into the image


@pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (Docker)")
def test_vitest_in_sandbox(project, tmp_path):
    from qap.sandbox import DockerSandbox, ProjectSandbox
    from qap.validation.failure import NotReproduced, verify_failure

    plugin = NodePlugin()
    sb = ProjectSandbox(DockerSandbox("qap-sandbox:latest"),
                        plugin.sandbox_profile(project, Settings(database_url="x")), key="test-node")
    support = plugin.support_files(project)
    run = dict(sandbox=sb, plugin=plugin, repo_path=project.repo_path, setup=None, network=False, timeout_s=300)

    weather = "tests/qap/weather.test.js"
    ev = verify_failure(files={**support, weather: (SEEDS / "weather.test.js").read_text()}, test_path=weather,
                        test_command=plugin.test_command(project, weather), runs=3, **run)
    assert "expected 98 to be 98.1" in ev.failure_output

    badge = "tests/qap/badge.test.js"  # JSX in .js + @/ alias + react/jsx-runtime: must PASS (control)
    with pytest.raises(NotReproduced, match="passed"):
        verify_failure(files={**support, badge: (SEEDS / "badge.test.js").read_text()}, test_path=badge,
                       test_command=plugin.test_command(project, badge), runs=1, **run)

    # after the fix, the rounding test passes (compass assertion still fails → split check)
    subprocess.run(["git", "apply", str(SEEDS / "f-rounding.diff")], cwd=project.repo_path, check=True)
    subprocess.run(["git", "commit", "-qam", "fix rounding"], cwd=project.repo_path, check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})
    ev2 = verify_failure(files={**support, weather: (SEEDS / "weather.test.js").read_text()}, test_path=weather,
                         test_command=plugin.test_command(project, weather), runs=1, **run)
    assert "98.1" not in ev2.failure_output and "'N'" in ev2.failure_output or "NNW" in ev2.failure_output


def test_jsconfig_with_globs_and_comments(tmp_path):
    from qap.plugins.node import _load_json

    f = tmp_path / "jsconfig.json"
    f.write_text('{\n  // comment\n  "compilerOptions": {"paths": {"@/*": ["./*"]}, /* block */ },\n'
                 '  "include": ["**/*.js", "**/*.jsx"],\n}\n')
    assert _load_json(f)["compilerOptions"]["paths"] == {"@/*": ["./*"]}
    assert _load_json(f)["include"] == ["**/*.js", "**/*.jsx"]
