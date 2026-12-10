"""`api` plugin: entry points, schema fuzzing, sandbox profile; Docker-gated detection on the fixture."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from qap.config import ProjectConfig, Settings
from qap.models import BugHypothesis, GeneratedTest
from qap.plugins import fuzz
from qap.plugins.api import ApiPlugin
from qap.plugins.base import RunContext
from tests.conftest import ROOT, git_init_repo
from tests.fakes.llm import FakeLLM

FIXTURE = ROOT / "fixtures" / "buggy-sample-api"
SEEDS = ROOT / "fixtures" / "seeds" / "buggy-sample-api"
RECORDING = ROOT / "tests" / "fakes" / "recordings" / "api_phase4.json"
SETTINGS = Settings(database_url="postgresql://unused")


def _project(repo: Path) -> ProjectConfig:
    return ProjectConfig.load(repo / "qap.yaml")


def _ctx(project: ProjectConfig, sandbox=None, llm=None) -> RunContext:
    return RunContext(project=project, run_id=None, run_dir=None, sandbox=sandbox, llm=llm)


def _hyp(hid: str, title: str, category: str = "edge_case", strategy: str = "") -> BugHypothesis:
    return BugHypothesis(id=hid, feature_id=None, title=title, rationale="r", category=category, priority="P1",
                         risk="low", test_strategy=strategy or title)


# ---------------------------------------------------------------------- unit (no Docker)


def test_detect_and_entry_points_from_openapi():
    p = ApiPlugin()
    project = _project(FIXTURE)
    assert p.detect(project)
    names = [e.name for e in p.entry_points(_ctx(project))]
    assert names == ["GET /health", "GET /items", "POST /items", "GET /items/{id}"]
    assert all(e.kind == "endpoint" and e.file == "openapi.json" for e in p.entry_points(_ctx(project)))


def test_entry_points_fall_back_to_code_routes(tmp_path):
    (tmp_path / "app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/users/{uid}')\ndef get_user(uid: int):\n"
        "    return {}\n\n@app.post('/users')\ndef create_user():\n    return {}\n")
    (tmp_path / "qap.yaml").write_text("project: t\nplugins: [api]\napi: {base_url: 'http://127.0.0.1:9000'}\n")
    eps = ApiPlugin().entry_points(_ctx(_project(tmp_path)))
    assert {e.name for e in eps} == {"GET /users/{uid}", "POST /users"}


def test_fuzz_cases_cover_boundaries_and_are_deterministic():
    spec = fuzz.load_spec("openapi.json", FIXTURE)
    post = next(op for op in fuzz.operations(spec) if op.key == "POST /items")
    ids = [c["id"] for c in fuzz.fuzz_cases(post)]
    for expected in ["baseline", "body_quantity_zero", "body_quantity_negative", "body_quantity_wrong_type_string",
                     "body_name_empty_string", "body_name_long_string", "body_name_missing", "body_quantity_missing",
                     "body_empty_object", "body_array", "body_not_json"]:
        assert expected in ids
    assert len(ids) == len(set(ids))
    assert fuzz.render_fuzz_test(post) == fuzz.render_fuzz_test(fuzz.operations(fuzz.load_spec("openapi.json", FIXTURE))[2])
    baseline = fuzz.fuzz_cases(post)[0]
    assert baseline["json"] == {"name": "widget", "quantity": 5}  # schema examples are used
    code = fuzz.render_fuzz_test(post)
    compile(code, "fuzz.py", "exec")
    assert '"201"' in code and "QAP_BASE_URL" in code


def test_fuzz_resolves_refs_and_required_2xx():
    spec = fuzz.load_spec("openapi.json", FIXTURE)
    get_item = next(op for op in fuzz.operations(spec) if op.key == "GET /items/{id}")
    assert get_item.responses["200"]["required"] == ["id", "name", "quantity"]
    path_cases = [c for c in fuzz.fuzz_cases(get_item) if c["id"].startswith("path_id_")]
    assert {c["path_params"]["id"] for c in path_cases} >= {0, -1, "not-a-number"}


def test_generate_tests_routes_validation_hypotheses_to_fuzzing():
    p = ApiPlugin()
    project = _project(FIXTURE)
    llm = FakeLLM.from_file(RECORDING)
    hyps = [_hyp("H-001", "GET /items page 1 skips the first items"),
            _hyp("H-002", "POST /items accepts or crashes on boundary quantities", category="validation")]
    tests = p.generate_tests(_ctx(project, llm=llm), hyps)
    by_h = {t.hypothesis_id: t for t in tests}
    assert set(by_h) == {"H-001", "H-002"}
    assert "fuzz" in by_h["H-002"].path and "POST" in by_h["H-002"].content
    assert by_h["H-001"].path == "tests/qap/test_h_001_items_first_page.py"
    assert by_h["H-001"].command.endswith(by_h["H-001"].path)
    assert len(llm.calls) == 1  # only the non-validation hypothesis went to the LLM


def test_fuzz_tests_one_per_operation():
    tests = ApiPlugin().fuzz_tests(_ctx(_project(FIXTURE)))
    assert len(tests) == 4 and len({t.path for t in tests}) == 4
    assert all(t.path.startswith("tests/qap/test_fuzz_") for t in tests)


def test_sandbox_profile(monkeypatch, tmp_path):
    p = ApiPlugin()
    prof = p.sandbox_profile(_project(FIXTURE), SETTINGS)
    assert prof.env["QAP_BASE_URL"] == "http://127.0.0.1:8080"
    assert "python app/server.py --port 8080" in prof.setup and "exit 97" in prof.setup
    assert prof.network is False
    monkeypatch.setenv("STAGING_TOKEN", "Bearer s3cret")
    (tmp_path / "qap.yaml").write_text(
        "project: t\nplugins: [api]\napi: {base_url: 'https://staging.example.com', auth_header_env: STAGING_TOKEN}\n")
    prof = p.sandbox_profile(_project(tmp_path), SETTINGS)
    assert prof.network is True and prof.env["QAP_API_AUTH"] == "Bearer s3cret" and not prof.setup


# ---------------------------------------------------------------------- Docker (QAP_E2E=1)

e2e = pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (needs Docker)")

CONTROL = GeneratedTest(path="tests/qap/test_control_health.py", command="", content='''import os

import httpx


def test_health():
    r = httpx.get(os.environ["QAP_BASE_URL"] + "/health", timeout=10)
    assert r.status_code == 200 and r.json() == {"status": "ok"}
''')


@e2e
def test_api_fixture_bugs_detected_in_docker_and_fixed_by_patches(tmp_path):
    from qap.sandbox import DockerSandbox, ProjectSandbox

    repo = git_init_repo(FIXTURE, tmp_path / "api")
    project = _project(repo)
    p = ApiPlugin()
    sb = ProjectSandbox(DockerSandbox("qap-sandbox:latest"), p.sandbox_profile(project, SETTINGS), key="test-api")
    ctx = _ctx(project, sandbox=sb, llm=FakeLLM.from_file(RECORDING))
    control = CONTROL.model_copy(update={"command": p.test_command(project, CONTROL.path)})
    tests = p.fuzz_tests(ctx) + p.generate_tests(ctx, [_hyp("H-001", "GET /items page 1 skips the first items")])
    tests.append(control)

    results = {r.test.path: r for r in p.run_tests(ctx, tests, repair=False)}
    status = {path: ("FAIL" if r.failed else p.classify_failure(r.exit_code, r.output)) for path, r in results.items()}
    print(status)
    post_fuzz = next(path for path in results if "fuzz_post_items" in path)
    assert results[post_fuzz].failed
    assert "body_quantity_zero" in results[post_fuzz].output  # bug: 500 on quantity 0
    assert "undocumented status 200" in results[post_fuzz].output  # bug: 200 instead of 201
    assert results["tests/qap/test_h_001_items_first_page.py"].failed  # bug: pagination off by one
    assert status[control.path] == "pass"
    assert status[next(path for path in results if "fuzz_get_items_id" in path)] == "pass"
    assert status[next(path for path in results if "fuzz_get_health" in path)] == "pass"

    for patch in sorted((SEEDS / "patches").glob("*.diff")):
        subprocess.run(["git", "-C", str(repo), "apply", str(patch)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix"],
                   check=True)
    fixed = p.run_tests(ctx, tests, repair=False)
    assert all(p.classify_failure(r.exit_code, r.output) == "pass" for r in fixed), \
        {r.test.path: r.output[-800:] for r in fixed if r.exit_code}
