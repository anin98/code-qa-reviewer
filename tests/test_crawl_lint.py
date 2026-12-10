"""crawl and lint bug sources: parsing/grouping offline; the crawler for real in Docker (QAP_E2E=1)."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qap.crawl import auto_routes, crawl, docker_url, to_reports
from qap.lint import detect, parse
from qap.lint import to_reports as lint_reports

e2e = pytest.mark.skipif(os.environ.get("QAP_E2E") != "1", reason="set QAP_E2E=1 (needs Docker)")


# ------------------------------------------------------------------ crawl, offline


def test_docker_url_rewrites_only_local_hosts():
    assert docker_url("http://localhost:3000/x") == "http://host.docker.internal:3000/x"
    assert docker_url("http://127.0.0.1:8000") == "http://host.docker.internal:8000"
    assert docker_url("https://staging.example.org") == "https://staging.example.org"


def test_auto_routes_skips_dynamic_and_sorts():
    class R:
        def __init__(self, path, kind="page", methods=None):
            self.path, self.kind, self.methods = path, kind, methods or []

    class G:
        routes = [R("/b/c"), R("/a"), R("/"), R("/items/[id]"), R("/users/{id}", "endpoint", ["GET"]),
                  R("/api/x", "endpoint", ["POST"]), R("/a"), R("/root", "layout")]

    assert auto_routes(G()) == ["/", "/a", "/b/c"]


def test_crawl_reports_group_same_error_across_pages():
    result = {"login": {"ok": True}, "pages": [
        {"route": "/a", "status": 200, "errors": [
            {"kind": "exception", "message": "TypeError: x is undefined (item 12)", "stack": "at f (a.js:1)"},
            {"kind": "request_failed", "message": "GET https://analytics.example.com/t failed", "url": "https://analytics.example.com/t"},
            {"kind": "console", "message": "Download the React DevTools for a better experience"}]},
        {"route": "/b", "status": 200, "errors": [
            {"kind": "exception", "message": "TypeError: x is undefined (item 99)", "stack": ""}]},
        {"route": "/c", "status": 404, "errors": []},
    ]}
    reps = to_reports(result, "http://localhost:3000", {"login": {"path": "/signin"}})
    titles = [r.title for r in reps]
    assert len(reps) == 2, titles  # same exception merged; analytics + devtools noise dropped
    assert titles[0].startswith("Uncaught exception on /a (+1 more pages)")
    assert "GET /c returned 404" in titles[1]
    assert "/signin" in reps[0].body and "- /b" in reps[0].body
    # stable ids: the same error gets the same id next run (so it isn't reported twice)
    assert reps[0].id == to_reports(result, "http://localhost:3000", {})[0].id


# ------------------------------------------------------------------ lint, offline


def test_lint_detects_project_linter(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"eslint": "^8"}}))
    assert detect(tmp_path) is None  # eslint installed but no config → not used
    (tmp_path / ".eslintrc.json").write_text("{}")
    assert detect(tmp_path)[1] == "eslint-json"
    py = tmp_path / "py"
    py.mkdir()
    (py / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    assert detect(py)[1] == "ruff-json"
    empty = tmp_path / "none"
    empty.mkdir()
    assert detect(empty) is None


def test_lint_parsers_and_grouping():
    eslint = json.dumps([{"filePath": "/workspace/app/a.js", "messages": [
        {"ruleId": "react-hooks/rules-of-hooks", "severity": 2, "message": "Hook called conditionally", "line": 4, "column": 3},
        {"ruleId": "react-hooks/rules-of-hooks", "severity": 2, "message": "Hook called conditionally", "line": 9, "column": 3},
        {"ruleId": "no-unused-vars", "severity": 1, "message": "unused", "line": 1, "column": 1}]}])
    f = parse(eslint, "eslint-json")
    assert [x["line"] for x in f] == [4, 9] and f[0]["file"] == "app/a.js"  # warnings dropped
    ruff = json.dumps([{"code": "F821", "message": "Undefined name `x`", "filename": "/workspace/pkg/m.py",
                        "location": {"row": 3, "column": 5}}])
    assert parse(ruff, "ruff-json")[0] == {"rule": "F821", "file": "pkg/m.py", "line": 3, "col": 5,
                                           "message": "Undefined name `x`"}
    text = "./pkg/m.py:7:1: E999 SyntaxError: invalid syntax\nsrc/x.ts:2:5: error TS2304: Cannot find name 'y'.\n"
    t = parse(text, "text")
    assert (t[0]["rule"], t[0]["file"], t[0]["line"]) == ("E999", "pkg/m.py", 7)
    assert t[1]["file"] == "src/x.ts" and "Cannot find name" in t[1]["message"]
    reps = lint_reports(f + parse(ruff, "ruff-json"), {"exclude_rules": ["F821"]}, "eslint")
    assert len(reps) == 1 and "(+1 more)" in reps[0].title and "`app/a.js:9`" in reps[0].body


# ------------------------------------------------------------------ crawl, real browser in Docker


PAGES = {
    "/": '<a href="/ok">ok</a> <a href="/broken">broken</a> <a href="/logout">log out</a> <a href="/gone">gone</a>',
    "/ok": "<p>fine</p>",
    "/broken": "<script>console.error('boom: widget failed'); fetch('/api/fail'); null.x;</script>",
    "/login": '<form onsubmit="event.preventDefault(); document.cookie=\'s=1\'; location.href=\'/\'">'
              '<input type="email" name="email"><input type="password" name="password"><button>Log in</button></form>',
    "/logout": "<p>logged out</p>",
}


@pytest.fixture
def site():
    hits: list[str] = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            hits.append(path)
            if path == "/api/fail":
                self.send_response(500)
                self.end_headers()
                return
            body = PAGES.get(path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write((body or "not found").encode())

    srv = ThreadingHTTPServer(("0.0.0.0", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"url": f"http://localhost:{srv.server_address[1]}", "hits": hits}
    srv.shutdown()


@e2e
def test_crawl_real_browser_with_login(site, monkeypatch):
    monkeypatch.setenv("QAP_CRAWL_USER", "tester@example.com")
    monkeypatch.setenv("QAP_CRAWL_PASSWORD", "test-only")
    opts = {"base_url": site["url"], "routes": ["/"], "login": {"path": "/login"}, "max_pages": 10}
    reps = crawl(None, opts)
    by_kind = {r.title.split(" on ")[0] for r in reps}
    assert {"Uncaught exception", "Console error", "Server error", "Page error"} <= by_kind, [r.title for r in reps]
    assert any("/gone" in r.title and "404" in r.title for r in reps)
    assert "/logout" not in site["hits"]  # risky page never visited
    assert crawl.last_result["login"]["ok"] is True
    assert {p["route"] for p in crawl.last_result["pages"]} == {"/", "/ok", "/broken", "/gone"}


# ------------------------------------------------------------------ serena (optional), offline


def test_serena_links_reach_the_feature_prompt(monkeypatch, tmp_path):
    from qap.config import ProjectConfig
    from qap.models import EntryPoint, FeatureList
    from qap.plugins.base import RunContext
    from qap.plugins.python import PythonPlugin
    from qap.serena import _files_in

    assert _files_in('{"app/page.js": {"Function": []}, "tests/a.test.js": {}}') == ["app/page.js", "tests/a.test.js"]
    ep = EntryPoint(name="pkg.mod.charge", kind="function", file="pkg/mod.py", line=3)
    monkeypatch.setattr(PythonPlugin, "entry_points", lambda self, ctx: [ep])
    monkeypatch.setattr("qap.serena.used_by", lambda repo, eps, opts: {("pkg/mod.py", "pkg.mod.charge"): ["app/checkout.py"]})
    seen = {}

    class LLM:
        def structured(self, name, variables, schema, **kw):
            seen.update(variables)
            return FeatureList(features=[])

    (tmp_path / "qap.yaml").write_text("project: t\nserena: {enabled: true}\n")
    ctx = RunContext(project=ProjectConfig.load(tmp_path / "qap.yaml"), run_id=None, run_dir=None, sandbox=None, llm=LLM())
    PythonPlugin().extract_features(ctx)
    assert "← used by: app/checkout.py" in seen["entry_points"]
