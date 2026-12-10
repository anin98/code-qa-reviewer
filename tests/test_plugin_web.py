"""Web plugin: classification, healer guard, config/support files, entry points (unit);
generation → run in the Playwright sandbox → seeded bugs fail, control passes, fixes pass,
healer repairs a locator (Docker, QAP_E2E=1)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from qap.config import ProjectConfig, Settings
from qap.models import BugHypothesis, Feature, GeneratedTest
from qap.plugins.base import RunContext, assertions_preserved, load_plugins
from qap.plugins.web import (CONFIG_PATH, WEB_IMAGE, WebPlugin, classify_playwright, expect_signatures,
                             playwright_assertions_preserved)
from qap.testing.fake_llm import FakeLLM
from tests.conftest import ROOT, git_init_repo

FIXTURE = ROOT / "fixtures" / "buggy-sample-web"
SEEDS = ROOT / "fixtures" / "seeds" / "buggy-sample-web"
RECORDING = ROOT / "tests" / "fakes" / "recordings" / "web_phase3.json"
SETTINGS = Settings(database_url="postgresql://unused")

# ----------------------------------------------------------------------------- realistic outputs
# Modelled on real Playwright 1.65 line-reporter output against the fixture (the Docker tests below
# also classify real outputs end to end).

ASSERT_WRONG_TEXT = """Running 1 test using 1 worker
  1) [chromium] › tests/qap/h_001_counter.spec.js:3:5 › removing an active task decrements the counter

    Error: expect(locator).toHaveText(expected) failed

    Locator:  getByTestId('count')
    Expected: "1 item left"
    Received: "2 items left"
    Timeout:  5000ms

    Call log:
      - Expect "toHaveText" with timeout 5000ms
      - waiting for getByTestId('count')
        9 × locator resolved to <span id="count" data-testid="count">2 items left</span>
          - unexpected value "2 items left"

      10 |   await page.getByRole('button', { name: 'Remove Buy milk' }).click();
    > 11 |   await expect(page.getByTestId('count')).toHaveText('1 item left');
         |                                           ^

  1 failed
    [chromium] › tests/qap/h_001_counter.spec.js:3:5 › removing an active task decrements the counter
"""

ASSERT_ELEMENT_MISSING = """Running 1 test using 1 worker
  1) [chromium] › tests/qap/h_002_empty.spec.js:3:5 › submitting an empty task shows a validation message

    Error: expect(locator).toHaveText(expected) failed

    Locator: getByRole('alert')
    Expected: "Please enter a task"
    Timeout: 5000ms
    Error: element(s) not found

    Call log:
      - Expect "toHaveText" with timeout 5000ms
      - waiting for getByRole('alert')

  1 failed
"""

ASSERT_OLD_STYLE = """  1) [chromium] › x.spec.js:3:5 › t
    Error: Timed out 5000ms waiting for expect(locator).toHaveCount(expected)

    Locator: getByRole('listitem')
    Expected: 1
    Received: 2

  1 failed
"""

ASSERT_VALUE = """  1) [chromium] › x.spec.js:3:5 › t
    Error: expect(received).toBe(expected) // Object.is equality

    Expected: 1
    Received: 2

  1 failed
"""

ACTION_LOCATOR_TIMEOUT = """Running 1 test using 1 worker
  1) [chromium] › tests/qap/h_005_counter.spec.js:3:5 › removing an active task decrements the counter

    TimeoutError: locator.click: Timeout 10000ms exceeded.
    Call log:
      - waiting for getByRole('button', { name: 'Delete Buy milk' })

      9 |   }
    > 10 |   await page.getByRole('button', { name: 'Delete Buy milk' }).click();
         |                                                                ^
      11 |   await expect(page.getByTestId('count')).toHaveText('1 item left');

  1 failed
"""

ACTION_TEST_TIMEOUT = """  1) [chromium] › x.spec.js:3:5 › t
    Test timeout of 30000ms exceeded.

    Error: locator.fill: Test timeout of 30000ms exceeded.
    Call log:
      - waiting for getByLabel('Title')

  1 failed
"""

STRICT = """    Error: expect(locator).toBeVisible() failed
    Error: strict mode violation: getByRole('button') resolved to 5 elements:
  1 failed
"""

CONN_REFUSED = """    Error: page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:8000/index.html
  1 failed
"""

NO_TESTS = """Error: No tests found.
Make sure that arguments are regular expressions matching test files.
"""

SYNTAX = """Error: tests/qap/h_001.spec.js: SyntaxError: Unexpected token (4:2)
  1 error was not a part of any test, see above for details
"""

APP_NOT_READY = "[qap] app not ready at http://127.0.0.1:8000/index.html\nTraceback ... OSError: [Errno 98]\n"

PASSED = """Running 1 test using 1 worker
  1 passed (1.4s)
"""


@pytest.mark.parametrize("output,exit_code,expected", [
    (ASSERT_WRONG_TEXT, 1, "fail"),
    (ASSERT_ELEMENT_MISSING, 1, "fail"),  # the expected element never appeared: observable behaviour
    (ASSERT_OLD_STYLE, 1, "fail"),
    (ASSERT_VALUE, 1, "fail"),
    (ACTION_LOCATOR_TIMEOUT, 1, "error"),  # a step couldn't run: healer territory
    (ACTION_TEST_TIMEOUT, 1, "error"),
    (STRICT, 1, "error"),
    (CONN_REFUSED, 1, "error"),
    (NO_TESTS, 1, "error"),
    (SYNTAX, 1, "error"),
    (APP_NOT_READY, 97, "error"),
    (PASSED, 0, "pass"),
    ("", 0, "error"),  # exit 0 but nothing ran
])
def test_classify(output, exit_code, expected):
    assert classify_playwright(exit_code, output) == expected


# ----------------------------------------------------------------------------- healer guard

ORIG = """import { test, expect } from '@playwright/test';
test('t', async ({ page }) => {
  await page.goto('/index.html');
  await page.getByRole('button', { name: 'Delete Buy milk' }).click();
  await expect(page.getByTestId('count')).toHaveText('1 item left');
  await expect(page.locator('li.item')).toHaveCount(1);
});
"""


def test_locator_only_repair_is_accepted():
    fixed = ORIG.replace("name: 'Delete Buy milk'", "name: 'Remove Buy milk'").replace(
        "page.locator('li.item')", "page.getByRole('list', { name: 'Tasks' }).getByRole('listitem')")
    assert playwright_assertions_preserved(ORIG, fixed)
    # The line-based shared check alone would reject a locator change inside expect(...):
    assert not assertions_preserved(ORIG, fixed)


@pytest.mark.parametrize("mutate", [
    lambda s: s.replace("toHaveText('1 item left')", "toHaveText('2 items left')"),  # expected value
    lambda s: s.replace("toHaveText('1 item left')", "toContainText('item')"),  # matcher
    lambda s: s.replace(".toHaveCount(1)", ".not.toHaveCount(1)"),  # negation
    lambda s: s.replace("  await expect(page.locator('li.item')).toHaveCount(1);\n", ""),  # removed
    lambda s: s.replace("toHaveCount(1)", "toHaveCount(1, { timeout: 1 })"),  # options are part of args
])
def test_assertion_changes_are_rejected(mutate):
    assert not playwright_assertions_preserved(ORIG, mutate(ORIG))


def test_expect_signatures_handles_nesting_and_strings():
    src = "await expect(page.getByText('a (b) \\'c\\'')).toHaveText(['x', 'y)']);\nexpect.soft(v).toBe(2)"
    sigs = expect_signatures(src)
    assert ("", "", "toHaveText", "['x','y)']") in sigs and (".soft", "", "toBe", "2") in sigs


# ----------------------------------------------------------------------------- config / profile / entry points


@pytest.fixture
def web_repo(tmp_path) -> Path:
    return git_init_repo(FIXTURE, tmp_path / "todo")


def _project(repo: Path, **web) -> ProjectConfig:
    cfg = ProjectConfig.load(repo / "qap.yaml")
    cfg.web.update(web)
    return cfg


def test_registered_and_detects(web_repo):
    assert load_plugins()["web"] is WebPlugin
    assert WebPlugin().detect(_project(web_repo))
    p = _project(web_repo)
    p.web = {}
    assert not WebPlugin().detect(p)


def test_conventions_use_seed_test(web_repo):
    conv = WebPlugin().conventions(_project(web_repo))
    assert conv.framework == "playwright test" and conv.file_suffix == ".spec.js"
    assert "adding a task shows it in the list and updates the counter" in conv.example
    assert "http://127.0.0.1:8000" in conv.notes


def test_support_files_and_commands(web_repo):
    proj = _project(web_repo)
    plugin = WebPlugin()
    cfg = plugin.support_files(proj)[CONFIG_PATH]
    assert "baseURL: \"http://127.0.0.1:8000\"" in cfg and "tests/e2e/seed.spec.js" in cfg
    assert "retries: 0" in cfg and "webServer:" not in cfg
    assert plugin.test_command(proj, "tests/qap/a.spec.js").endswith(f"test -c {CONFIG_PATH} tests/qap/a.spec.js")


def test_sandbox_profile_local_app(web_repo):
    prof = WebPlugin().sandbox_profile(_project(web_repo), SETTINGS)
    assert prof.base_image == WEB_IMAGE and prof.network is False and prof.prepare is None
    assert "python3 -m http.server 8000" in prof.setup and "curl -fsS" in prof.setup
    assert prof.setup.index("ln -sfn") < prof.setup.index("nohup")


def test_sandbox_profile_external_url_and_node_deps(web_repo):
    (web_repo / "package.json").write_text('{"name": "x", "dependencies": {}}')
    proj = _project(web_repo, base_url="https://staging.example.org", start_command=None)
    prof = WebPlugin().sandbox_profile(proj, SETTINGS)
    assert prof.network is True
    assert prof.prepare and "/deps" in prof.prepare and "package.json" in prof.key_files
    assert "nohup" not in prof.setup


def test_entry_points_static_pages_and_handlers(web_repo):
    proj = _project(web_repo)
    ctx = RunContext(project=proj, run_id=None, run_dir=None, sandbox=None)
    eps = WebPlugin().entry_points(ctx)
    pages = [e for e in eps if e.kind == "page"]
    assert [(e.name, e.doc) for e in pages] == [("/index.html", "Tiny Todo")]
    handlers = {e.name.rsplit(".", 1)[-1] for e in eps if e.kind == "handler"}
    assert {"addTodo", "removeTodo", "visibleTodos"} <= handlers


class _Ctx:
    """Minimal ctx for repair_test: only llm/run_id are used."""

    def __init__(self, llm):
        self.llm, self.run_id = llm, None


def test_healer_rejects_assertion_rewrite_and_accepts_locator_fix(web_repo):
    plugin = WebPlugin()
    conv = plugin.conventions(_project(web_repo))
    t = GeneratedTest(path="tests/qap/h_009_x.spec.js", content=ORIG, command="x")
    cheat = FakeLLM({"repair_test": [{"response": {"filename": "x.spec.js",
                                                   "content": ORIG.replace("'1 item left'", "'2 items left'")}}]})
    assert plugin.repair_test(_Ctx(cheat), conv, t, ACTION_LOCATOR_TIMEOUT) is None
    honest = FakeLLM({"repair_test": [{"response": {"filename": "x.spec.js",
                                                    "content": ORIG.replace("Delete", "Remove")}}]})
    fixed = plugin.repair_test(_Ctx(honest), conv, t, ACTION_LOCATOR_TIMEOUT)
    assert fixed is not None and "Remove Buy milk" in fixed.content and fixed.path == t.path


# ----------------------------------------------------------------------------- Docker e2e

e2e = pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (needs Docker)")


def _ensure_image():
    if subprocess.run(["docker", "image", "inspect", WEB_IMAGE], capture_output=True).returncode != 0:
        subprocess.run(["docker", "build", "-t", WEB_IMAGE, "-f", str(ROOT / "docker" / "web.Dockerfile"),
                        str(ROOT / "docker")], check=True)


def _ctx(repo: Path, llm=None) -> RunContext:
    from qap.sandbox import DockerSandbox, ProjectSandbox

    proj = _project(repo)
    plugin = WebPlugin()
    sb = ProjectSandbox(DockerSandbox("qap-sandbox:latest"), plugin.sandbox_profile(proj, SETTINGS), key="test-web")
    return RunContext(project=proj, run_id=None, run_dir=None, sandbox=sb,
                      llm=llm or FakeLLM.from_file(RECORDING))


HYPS = [
    BugHypothesis(id="H-001", feature_id="F-001", title="Counter not decremented when an active task is removed",
                  rationale="removeTodo never touches state.left", category="state", priority="P1", risk="low",
                  test_strategy="add two tasks, remove one, expect '1 item left'"),
    BugHypothesis(id="H-002", feature_id="F-001", title="Empty task accepted without validation message",
                  rationale="addTodo checks rawTitle === null", category="validation", priority="P1", risk="low",
                  test_strategy="submit whitespace, expect alert and no item"),
    BugHypothesis(id="H-003", feature_id="F-002", title="Completed filter shows active tasks",
                  rationale="completed predicate is !t.done", category="edge_case", priority="P1", risk="low",
                  test_strategy="complete one of two tasks, filter Completed, expect only it"),
    BugHypothesis(id="H-004", feature_id="F-001", title="Adding a task works (control)", rationale="control",
                  category="other", priority="P3", risk="low", test_strategy="add one task"),
]


@e2e
def test_generated_specs_find_seeded_bugs_and_control_passes(web_repo):
    _ensure_image()
    plugin = WebPlugin()
    ctx = _ctx(web_repo)
    feature = Feature(id="F-001", name="Manage tasks", description="add/remove/complete", entry_points=["/index.html"],
                      source_refs=["app/app.js:1"], target_type="web")
    tests = plugin.generate_tests(ctx, HYPS, {"F-001": feature})
    assert [t.hypothesis_id for t in tests] == ["H-001", "H-002", "H-003", "H-004"]
    assert all(t.path.startswith("tests/qap/") and t.path.endswith(".spec.js") for t in tests)
    # The generation prompt carried a real page snapshot (locators grounded in the rendered page).
    prompt = ctx.llm.calls[0][1]["content"]
    assert "ARIA snapshot" in prompt and "New task" in prompt

    results = plugin.run_tests(ctx, tests, repair=False)
    by_h = {r.test.hypothesis_id: r for r in results}
    for h in ("H-001", "H-002", "H-003"):
        assert by_h[h].failed, (h, by_h[h].output)
    assert not by_h["H-004"].failed and classify_playwright(by_h["H-004"].exit_code, by_h["H-004"].output) == "pass", \
        by_h["H-004"].output


@e2e
@pytest.mark.parametrize("slug,hyp", [("counter-after-remove", "H-001"), ("empty-task-validation", "H-002"),
                                      ("completed-filter-inverted", "H-003")])
def test_fix_patch_makes_spec_pass(web_repo, slug, hyp):
    _ensure_image()
    subprocess.run(["git", "-C", str(web_repo), "apply", str(SEEDS / "patches" / f"{slug}.diff")], check=True)
    subprocess.run(["git", "-C", str(web_repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix"],
                   check=True)
    plugin = WebPlugin()
    ctx = _ctx(web_repo)
    spec = (SEEDS / "specs" / f"{slug}.spec.js").read_text()
    t = GeneratedTest(hypothesis_id=hyp, path=f"tests/qap/{slug}.spec.js", content=spec,
                      command=plugin.test_command(ctx.project, f"tests/qap/{slug}.spec.js"))
    [r] = plugin.run_tests(ctx, [t], repair=False)
    assert classify_playwright(r.exit_code, r.output) == "pass", r.output


@e2e
def test_seed_and_reference_specs_via_suite_command(web_repo):
    """The suite command runs the seed spec (passes) plus qap specs; reference specs fail on the buggy app."""
    _ensure_image()
    plugin = WebPlugin()
    ctx = _ctx(web_repo)
    files = {f"tests/qap/{p.name}": p.read_text() for p in (SEEDS / "specs").glob("*.spec.js")}
    with plugin._workspace(ctx, files) as tmp:
        ws = Path(tmp) / "ws"
        res = ctx.sandbox.run(plugin.default_suite_command(ctx.project), ws, timeout_s=300)
    assert "3 failed" in res.output and "1 passed" in res.output, res.output
    assert plugin.classify_failure(res.exit_code, res.output) == "fail"


@e2e
def test_healer_fixes_locator_then_test_fails_on_real_bug(web_repo):
    _ensure_image()
    plugin = WebPlugin()
    ctx = _ctx(web_repo)
    hyp = BugHypothesis(id="H-005", feature_id=None, title="Counter after remove (broken locator)", rationale="r",
                        category="state", priority="P1", risk="low", test_strategy="s")
    [t] = plugin.generate_tests(ctx, [hyp])
    with plugin._workspace(ctx, {t.path: t.content}) as tmp:
        first = plugin.run_one(ctx, Path(tmp) / "ws", t)
    assert classify_playwright(first.exit_code, first.output) == "error", first.output
    assert "locator.click" in first.output
    [r] = plugin.run_tests(ctx, [t], repair=True)
    assert r.failed, r.output
    assert "Remove Buy milk" in r.test.content and "Expected" in r.output


@e2e
def test_snapshot_degrades_gracefully_when_app_unreachable(web_repo):
    _ensure_image()
    plugin = WebPlugin()
    proj = _project(web_repo, start_command=None)  # nothing serves base_url
    from qap.sandbox import DockerSandbox, ProjectSandbox

    sb = ProjectSandbox(DockerSandbox("qap-sandbox:latest"), plugin.sandbox_profile(proj, SETTINGS), key="test-web")
    ctx = RunContext(project=proj, run_id=None, run_dir=None, sandbox=sb)
    out = plugin.extra_test_context(ctx, None, None)
    assert out == "" or "could not load" in out
