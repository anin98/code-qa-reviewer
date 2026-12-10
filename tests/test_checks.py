"""Layout / accessibility / speed / security checks: report building offline; the crawler checks for
real in Docker (QAP_E2E=1)."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qap.crawl import _checks, _protected, crawl, to_reports
from qap.security import parse_gitleaks, parse_semgrep
from qap.security import to_reports as security_reports

e2e = pytest.mark.skipif(not os.environ.get("QAP_E2E"), reason="needs Docker + qap-sandbox-web (QAP_E2E=1)")
BASE = "http://localhost:3000"


def _page(route, **kw):
    return {"route": route, "status": 200, "final": route, "errors": [], "layout": [], "a11y": [], "perf": None,
            "headers": None, "cookies": [], "insecure_requests": [], **kw}


# ------------------------------------------------------------------ crawl findings → reports, offline


def test_checks_option_forms():
    assert _checks({}) == {"errors": True, "layout": True, "a11y": True, "perf": True, "security": True}
    assert _checks({"checks": {"perf": False}})["perf"] is False
    assert _checks({"checks": ["errors", "layout"]}) == {"errors": True, "layout": True, "a11y": False,
                                                         "perf": False, "security": False}


def test_layout_findings_group_by_kind_and_viewport():
    over = {"kind": "overflow", "viewport": "mobile", "size": "390x844", "detail": "page is 512px wide",
            "elements": ['table.results "Score"']}
    result = {"pages": [_page("/a", layout=[over]), _page("/b", layout=[over]),
                        _page("/c", layout=[{**over, "viewport": "desktop", "size": "1280x800"}])]}
    reps = [r for r in to_reports(result, BASE, {}) if r.id.startswith("LAYOUT")]
    assert len(reps) == 2
    assert reps[0].title.startswith("Page is wider than the screen on mobile (390x844): /a (+1 more pages)")
    assert "390x844 browser window" in reps[0].body and "scrollWidth" in reps[0].body
    assert reps[0].id == to_reports(result, BASE, {})[0].id  # stable ids across runs


def test_a11y_findings_most_severe_first():
    v = lambda rid, impact: {"id": rid, "impact": impact, "help": f"help {rid}", "url": "https://dequeuniversity.com/x",
                             "nodes": [{"target": "button.go", "summary": "Fix any of the following: ..."}]}
    result = {"pages": [_page("/a", a11y=[v("color-contrast", "serious"), v("button-name", "critical")]),
                        _page("/b", a11y=[v("color-contrast", "serious")])]}
    reps = [r for r in to_reports(result, BASE, {}) if r.id.startswith("A11Y")]
    assert [r.title.split(":")[0] for r in reps] == ["Accessibility (critical)", "Accessibility (serious)"]
    assert "(+1 more pages)" in reps[1].title and "`button.go`" in reps[1].body and "axe.min.js" in reps[1].body


def test_perf_findings_use_thresholds_and_lighthouse():
    perf = lambda load, js: {"load_ms": load, "lcp_ms": 900, "cls": 0.01, "js_kb": js, "requests": 20,
                             "images": [{"url": "/hero.png", "kb": 2400}]}
    result = {"pages": [_page("/a", perf=perf(9000, 100)), _page("/b", perf=perf(1000, 100))],
              "lighthouse": [{"route": "/a", "failing": [{"id": "render-blocking-resources", "score": 0.2,
                                                          "title": "Eliminate render-blocking resources",
                                                          "value": "Potential savings of 900 ms"}]}]}
    reps = [r for r in to_reports(result, BASE, {"perf": {"load_ms": 5000}}) if r.id.startswith("PERF")]
    titles = [r.title for r in reps]
    assert any(t.startswith("Slow page load on /a: 9000ms (limit 5000ms)") for t in titles), titles
    assert not any("/b" in t for t in titles)
    assert any(t.startswith("Huge image (2400 KB): /hero.png") for t in titles)
    assert any("Lighthouse: Eliminate render-blocking resources on /a" == t for t in titles)
    assert "local dev server" in reps[0].body  # localhost numbers are flagged as dev-server numbers


def test_security_secrets_auth_and_headers():
    result = {
        "login": {"ok": True},
        "secrets": [{"kind": "admin_token", "where": "/assets/index.js", "detail": 'JWT with role "service_role"'},
                    {"kind": "admin_token", "where": "/assets/index.js"}],
        "auth": [{"route": "/host", "blocked": True, "final": "/login", "logged_in_final": "/host", "status": 200},
                 {"route": "/host/7/results", "blocked": False, "final": "/host/7/results",
                  "logged_in_final": "/host/7/results", "status": 200},
                 {"route": "/", "blocked": False, "final": "/", "logged_in_final": "/", "status": 200}],
        "pages": [_page("/", headers={"content-type": "text/html"},
                        cookies=[{"name": "session_id", "httpOnly": False, "secure": True, "sameSite": "Lax"}])],
    }
    local = [r for r in to_reports(result, BASE, {}) if r.id.startswith("SEC")]
    titles = [r.title for r in local]
    assert titles[0] == "Admin/service token exposed to the browser in /assets/index.js"
    assert len([t for t in titles if "token exposed" in t]) == 1  # same secret in the same file: one report
    assert "Page opens without login: /host/7/results" in titles
    assert "Page opens without login: /" not in titles  # / isn't under a protected prefix
    assert not any("header" in t or "cookie" in t.lower() for t in titles)  # headers skipped on localhost
    remote = [r.title for r in to_reports(result, "https://staging.example.org", {}) if r.id.startswith("SEC")]
    assert any("Missing security header content-security-policy" in t for t in remote)
    assert any("strict-transport-security" in t for t in remote)
    assert any(t.startswith("Session cookie 'session_id' is not HttpOnly") for t in remote)
    # security comes first, so a small report cap keeps the most serious findings
    assert to_reports(result, BASE, {"limit": 1})[0].title == titles[0]


def test_protected_prefixes_auto_and_explicit():
    result = {"auth": [{"route": "/host", "blocked": True}, {"route": "/admin/users", "blocked": True},
                       {"route": "/about", "blocked": False}]}
    assert _protected(result, {}) == ["/host", "/admin"]
    assert _protected(result, {"security": {"protected": ["/account/"]}}) == ["/account"]


def test_crawler_reports_go_to_web_plugin_when_enabled(monkeypatch, tmp_path):
    """A browser problem must be reproduced with Playwright, not the primary unit-test plugin."""
    import qap.crawl as c

    class FakeSandbox:
        def run(self, command, ws, **kw):
            (Path(ws) / "crawl-result.json").write_text(json.dumps(
                {"login": None, "pages": [_page("/", errors=[{"kind": "exception", "message": "boom"}])]}))
            return type("R", (), {"exit_code": 0, "output": ""})()

    project = type("P", (), {"plugins": ["node", "web"]})()
    reps = c.crawl(project, {"base_url": BASE, "routes": ["/"]}, sandbox=FakeSandbox())
    assert reps and all(r.plugin == "web" for r in reps)
    project.plugins = ["node"]
    assert all(r.plugin is None for r in c.crawl(project, {"base_url": BASE, "routes": ["/"]}, sandbox=FakeSandbox()))


# ------------------------------------------------------------------ security scanners, offline


def test_gitleaks_and_semgrep_parsing_and_reports():
    leaks = parse_gitleaks(json.dumps([
        {"RuleID": "generic-api-key", "Description": "Generic API Key", "File": "src/lib/api.js", "StartLine": 4,
         "Commit": "abcdef1234567890", "Date": "2026-11-01T10:00:00Z", "Secret": "REDACTED"},
        {"RuleID": "generic-api-key", "Description": "Generic API Key", "File": "src/lib/api.js", "StartLine": 9,
         "Commit": "bbbbbb1234567890", "Date": "2026-11-02T10:00:00Z", "Secret": "REDACTED"}]))
    semgrep = json.dumps({"results": [
        {"check_id": "javascript.react.security.audit.react-dangerouslysetinnerhtml", "path": "/workspace/src/Q.jsx",
         "start": {"line": 12}, "extra": {"severity": "ERROR", "message": "Detected dangerouslySetInnerHTML",
                                           "metadata": {"cwe": ["CWE-79: XSS"], "references": ["https://owasp.org"]}}},
        {"check_id": "javascript.lang.best-practice.x", "path": "src/a.js", "start": {"line": 1},
         "extra": {"severity": "INFO", "message": "meh"}}]})
    sast = parse_semgrep(semgrep, ["ERROR"])
    assert len(sast) == 1 and sast[0]["file"] == "src/Q.jsx" and "CWE-79" in sast[0]["cwe"]
    reps = security_reports(leaks, sast, {})
    assert [r.title for r in reps] == ["Secret committed (generic-api-key) in src/lib/api.js",
                                       "Security (error): react-dangerouslysetinnerhtml in src/Q.jsx"]
    assert "REDACTED" not in reps[0].body and "abcdef1234" in reps[0].body and "rotat" in reps[0].body
    assert security_reports(leaks, sast, {"exclude_rules": ["generic-api-key"]})[0].id.startswith("SAST")


# ------------------------------------------------------------------ routing in the right lane


def test_bug_report_plugin_field_defaults_to_primary():
    from qap.models import BugReport

    r = BugReport(id="X", title="t", body="b", source="s")
    assert r.plugin is None
    assert BugReport.model_validate({**r.model_dump(), "plugin": "web"}).plugin == "web"


def test_web_plugin_host_app_login_and_prefix(tmp_path, monkeypatch):
    from qap.config import ProjectConfig
    from qap.plugins.web import AUTH_FILE, WebPlugin

    monkeypatch.setenv("APP_USER", "tester@example.com")
    monkeypatch.setenv("APP_PASS", "pw")
    p = ProjectConfig(project="x", repo_path=tmp_path, plugins=["node", "web"],
                      web={"base_url": "http://localhost:3000",
                           "login": {"path": "/login", "user_env": "APP_USER", "password_env": "APP_PASS"}})
    w = WebPlugin()
    files = w.support_files(p)
    assert "MAP_LOCALHOST = true" in files["tests/qap/qap-browser.mjs"]
    assert "globalSetup" in files["tests/qap/playwright.config.mjs"] and "tests/qap/global-setup.mjs" in files
    assert "APP_USER" not in json.dumps(files)  # no env names or values baked into committed files
    prof = w.sandbox_profile(p, type("S", (), {"sandbox_image": "img"})())
    assert prof.network is True and prof.env["QAP_WEB_USER"] == "tester@example.com"
    notes = w.conventions(p).notes
    assert "'qap-test-'" in notes and "storageState" in notes and AUTH_FILE.startswith("/tmp/")
    assert "journeys" in w.hypothesis_notes(p)
    # app started inside the sandbox: no host mapping, no forced network
    p2 = p.model_copy(update={"web": {"base_url": "http://127.0.0.1:8000", "start_command": "python -m http.server"}})
    assert "MAP_LOCALHOST = false" in w.support_files(p2)["tests/qap/qap-browser.mjs"]
    assert w.sandbox_profile(p2, type("S", (), {"sandbox_image": "img"})()).network is False


def test_system_prompt_template_is_rendered():
    from qap.llm import Prompt

    p = Prompt.load("hypotheses")
    assert "{%" not in p.render_system({"max_items": None}) and "At most 4" in p.render_system({"max_items": 4})
    assert "Also consider: journeys" in p.render({"feature": type("F", (), {"id": "F-1", "name": "n", "description": "d",
                                                                          "entry_points": []})(),
                                                  "max_items": None, "notes": "journeys", "sources": {}})


# ------------------------------------------------------------------ the checks for real, in Docker

BAD_PAGE = """<!doctype html><html><head><title>t</title></head><body>
<div style="width:1600px">too wide</div>
<button style="position:absolute;left:10px;top:10px;width:120px;height:40px">One</button>
<button style="position:absolute;left:20px;top:15px;width:120px;height:40px">Two</button>
<p style="color:#bbb;background:#fff">low contrast text</p>
<img src="/missing.png" alt="x" width="50" height="50">
<script>window.cfg = {key: "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIiwiaXNzIjoieCJ9.c2lnbmF0dXJlLXZhbHVl"};</script>
</body></html>"""


@pytest.fixture
def bad_site():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = BAD_PAGE if self.path.split("?")[0] == "/" else None
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write((body or "nope").encode())

    srv = ThreadingHTTPServer(("0.0.0.0", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_address[1]}"
    srv.shutdown()


@e2e
def test_crawler_checks_real_browser(bad_site):
    reps = crawl(None, {"base_url": bad_site, "routes": ["/"], "follow_links": False,
                        "perf": {"lighthouse_pages": 1}})
    ids = {r.id.split("-")[0] for r in reps}
    titles = " | ".join(r.title for r in reps)
    assert {"SEC", "A11Y", "LAYOUT", "CRAWL"} <= ids, titles
    assert "Page is wider than the screen" in titles and "Buttons or links overlap" in titles
    assert "Broken image" in titles and "color-contrast" in " ".join(r.body for r in reps)
    assert "Admin/service token exposed" in titles
    assert crawl.last_result["lighthouse"] and "scores" in crawl.last_result["lighthouse"][0], crawl.last_result
