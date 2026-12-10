"""`api` target plugin: HTTP APIs tested with pytest + httpx, plus OpenAPI schema fuzzing.

Options (qap.yaml → `api:`):
  base_url        URL tests call, as seen from inside the sandbox (required). Point it at a
                  local or staging instance, never production.
  openapi         repo-relative path or URL of the OpenAPI document (optional; auto-detected).
  start_command   start the API inside the sandbox before each test run (optional), e.g.
                  "python app/server.py --port 8080"; it runs in the background from /workspace.
  ready_path      path polled until the API answers (default "/").
  auth_header_env host env var whose value is sent as the Authorization header
                  (QAP_API_AUTH inside the sandbox). Staging credentials only.

Tests read the base URL from QAP_BASE_URL and never hard-code hosts.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any
from urllib.parse import urlparse

from qap.config import ProjectConfig
from qap.models import BugHypothesis, EntryPoint, Feature, GeneratedTest, TestConventions
from qap.plugins import fuzz
from qap.plugins.base import RunContext
from qap.plugins.python import PythonPlugin
from qap.sandbox import SandboxProfile

EXAMPLE = '''import os

import httpx

BASE_URL = os.environ["QAP_BASE_URL"].rstrip("/")
HEADERS = {"Authorization": os.environ["QAP_API_AUTH"]} if os.environ.get("QAP_API_AUTH") else {}


def test_get_item_returns_the_requested_item():
    r = httpx.get(f"{BASE_URL}/items/1", headers=HEADERS, timeout=10)
    assert r.status_code == 200
    assert r.json()["id"] == 1
'''

LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


class ApiPlugin(PythonPlugin):
    name = "api"
    target_type = "api"

    # ------------------------------------------------------------------ options / spec
    def _opts(self, project: ProjectConfig) -> dict[str, Any]:
        return project.plugin_options("api")

    def spec_source(self, project: ProjectConfig) -> str | None:
        return self._opts(project).get("openapi") or fuzz.find_spec_file(project.repo_path)

    def spec(self, project: ProjectConfig) -> dict | None:
        cache = getattr(self, "_spec_cache", {})
        key = str(project.repo_path)
        if key not in cache:
            src = self.spec_source(project)
            cache[key] = fuzz.load_spec(src, project.repo_path) if src else None
            self._spec_cache = cache
        return cache[key]

    def operations(self, project: ProjectConfig) -> list[fuzz.Operation]:
        spec = self.spec(project)
        return fuzz.operations(spec) if spec else []

    # ------------------------------------------------------------------ plugin interface
    def detect(self, project: ProjectConfig) -> bool:
        return bool(self._opts(project).get("base_url")) or self.spec_source(project) is not None

    def conventions(self, project: ProjectConfig) -> TestConventions:
        return TestConventions(
            language="python", framework="pytest + httpx", test_dir="tests/qap", file_suffix=".py", example=EXAMPLE,
            notes=("Call the running API over HTTP with httpx. Read the base URL from os.environ['QAP_BASE_URL'] "
                   "and send HEADERS (from QAP_API_AUTH) on every request; never hard-code hosts or ports. "
                   "Don't import the server's code. Each test must be independent: create the data it needs "
                   "through the API first. Use timeout=10."))

    def sandbox_profile(self, project: ProjectConfig, settings) -> SandboxProfile:
        prof = super().sandbox_profile(project, settings)
        opts = self._opts(project)
        base_url = str(opts.get("base_url") or "http://127.0.0.1:8080").rstrip("/")
        prof.env = {**prof.env, "QAP_BASE_URL": base_url}
        auth_env = opts.get("auth_header_env")
        if auth_env and os.environ.get(auth_env):
            prof.env["QAP_API_AUTH"] = os.environ[auth_env]
        steps = [prof.setup] if prof.setup else []
        start = opts.get("start_command")
        if start:
            ready = base_url + (opts.get("ready_path") or "/")
            steps.append(
                "{ (nohup bash -c " + shlex.quote(start) + " > /tmp/qap-api.log 2>&1 &) ; "
                "for i in $(seq 1 150); do curl -s -o /dev/null " + shlex.quote(ready) + " && break; sleep 0.1; done; "
                "curl -s -o /dev/null " + shlex.quote(ready)
                + " || { echo '[qap] API did not start:'; cat /tmp/qap-api.log; exit 97; }; }")
        prof.setup = " && ".join(steps) or None
        host = urlparse(base_url).hostname or ""
        if not start and host not in LOCAL_HOSTS:
            prof.network = True  # remote (staging) API: tests need the network
        return prof

    def entry_points(self, ctx: RunContext) -> list[EntryPoint]:
        ops = self.operations(ctx.project)
        if ops:
            src = self.spec_source(ctx.project) or "openapi"
            return [EntryPoint(name=op.key, kind="endpoint", file=src, line=1, signature="", doc=op.summary)
                    for op in ops]
        g = ctx.code_graph()
        return [EntryPoint(name=f"{(r.methods or ['GET'])[0]} {r.path}", kind="endpoint", file=r.file, line=r.line,
                           signature=",".join(r.methods), doc=r.handler)
                for r in g.routes if r.kind in ("endpoint", "api")]

    def extra_test_context(self, ctx: RunContext, hyp: BugHypothesis | None, feature: Feature | None) -> str:
        ops = self.operations(ctx.project)
        if not ops:
            return f"Base URL inside the sandbox: QAP_BASE_URL={self._opts(ctx.project).get('base_url')}"
        wanted = self._matching_ops(ops, hyp, feature) or ops
        spec = self.spec(ctx.project) or {}
        parts = []
        for op in wanted[:8]:
            raw = fuzz.resolve((spec.get("paths") or {}).get(op.path, {}).get(op.method.lower(), {}), spec)
            parts.append(f"### {op.key}\n```json\n{json.dumps(raw, indent=1)[:2500]}\n```")
        return "OpenAPI operations:\n" + "\n".join(parts)

    # ------------------------------------------------------------------ fuzzing
    @staticmethod
    def _matching_ops(ops: list[fuzz.Operation], hyp: BugHypothesis | None, feature: Feature | None
                      ) -> list[fuzz.Operation]:
        text = " ".join(filter(None, [
            hyp.title if hyp else "", hyp.rationale if hyp else "", hyp.test_strategy if hyp else "",
            " ".join(feature.entry_points) if feature else ""]))
        hits = []
        for op in ops:
            if op.key in text or re.search(rf"(?<![\w/{{]){re.escape(op.path)}(?![\w/{{])", text):
                hits.append(op)
        # Prefer method-qualified matches when the text names a method.
        exact = [op for op in hits if op.key in text]
        return exact or hits

    @staticmethod
    def wants_fuzz(h: BugHypothesis) -> bool:
        return h.category == "validation" or "fuzz" in h.test_strategy.lower()

    def fuzz_test_for(self, project: ProjectConfig, op: fuzz.Operation, base_id: str,
                      hypothesis_id: str | None = None) -> GeneratedTest:
        path = self.test_filename(base_id, fuzz.op_slug(op))
        return GeneratedTest(hypothesis_id=hypothesis_id, path=path, content=fuzz.render_fuzz_test(op),
                             command=self.test_command(project, path))

    def fuzz_tests(self, ctx: RunContext) -> list[GeneratedTest]:
        """One deterministic schema-fuzz test per OpenAPI operation (no LLM, no hypotheses needed)."""
        return [self.fuzz_test_for(ctx.project, op, "fuzz") for op in self.operations(ctx.project)]

    def generate_tests(self, ctx: RunContext, hyps: list[BugHypothesis], features: dict[str, Feature] | None = None
                       ) -> list[GeneratedTest]:
        ops = self.operations(ctx.project)
        fuzzed: list[GeneratedTest] = []
        rest: list[BugHypothesis] = []
        for h in hyps:
            matched = self._matching_ops(ops, h, (features or {}).get(h.feature_id or "")) if ops else []
            if self.wants_fuzz(h) and matched:
                fuzzed += [self.fuzz_test_for(ctx.project, op, f"{h.id}_fuzz", h.id) for op in matched]
            else:
                rest.append(h)
        return fuzzed + (super().generate_tests(ctx, rest, features) if rest else [])
