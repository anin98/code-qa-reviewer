"""Web target plugin: Playwright Test specs against a running app.

- Features come from page routes in the code graph (Next.js app/pages dirs, server
  routes) plus static *.html files under the served directory.
- Tests are `@playwright/test` specs under tests/qap/, run in the `qap-sandbox-web`
  image (Playwright + Chromium). `web.start_command` starts the app *inside* the
  same container before each run, so test runs need no network unless
  `web.base_url` points elsewhere (it should be local or staging, never production).
- Test writing gets an accessibility (aria) snapshot of the relevant pages, so the
  LLM uses real roles/labels instead of guessing locators.
- The healer is the shared repair step, made Playwright-aware: a repair may change
  locators (also inside `expect(...)`), but every assertion's matcher, negation
  and expected value must stay identical.
- An app you run yourself on this machine (`base_url: http://localhost:3000`, no start_command)
  is reached from Docker by mapping `localhost` to the Docker host inside Chromium, so the app
  still sees `localhost` requests.
- `web.login: {path: /login, user_env: ..., password_env: ...}` logs in once before the tests
  (Playwright globalSetup + storageState), so tests start as a logged-in test user.
- Tests may click through several pages (user journeys) and create data; anything they create
  is named with `web.test_data_prefix` (default `qap-test-`) so it's easy to find and delete.
- `web.use_test_agents: true` (EXPERIMENTAL) plans and generates specs with
  Playwright Test Agents driven by Claude Code headless in the sandbox.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from qap.config import ProjectConfig
from qap.models import BugHypothesis, EntryPoint, Feature, GeneratedTest, TestConventions
from qap.plugins.base import BasePlugin, RunContext, _slug, assertions_preserved
from qap.sandbox import SandboxProfile, trim

PW_VERSION = "1.65.2"
WEB_IMAGE = "qap-sandbox-web:latest"
CONFIG_PATH = "tests/qap/playwright.config.mjs"
HELPER_PATH = "tests/qap/qap-browser.mjs"
SETUP_PATH = "tests/qap/global-setup.mjs"
AUTH_FILE = "/tmp/qap-auth.json"
DEFAULT_PREFIX = "qap-test-"
SNAPSHOT_SCRIPT = ".qap-snapshot.mjs"
PW_CLI = "node node_modules/@playwright/test/cli.js"
EXCLUDE = {".git", "node_modules", ".next", "out", "dist", "build", ".venv", "venv", "coverage", "tests",
           "test", "__tests__", "e2e", "playwright-report", "test-results"}

EXAMPLE = """import { test, expect } from '@playwright/test';

test('adding a task shows it in the list', async ({ page }) => {
  await page.goto('/');
  await page.getByLabel('New task').fill('Buy milk');
  await page.getByRole('button', { name: 'Add' }).click();
  await expect(page.getByRole('listitem')).toHaveCount(1);
  await expect(page.getByText('Buy milk')).toBeVisible();
});
"""

# --------------------------------------------------------------------------- failure classification

_PASSED = re.compile(r"\b\d+ passed\b")
_FAILED = re.compile(r"\b\d+ failed\b")
# A step (not an assertion) could not run: the locator for an action never resolved, the page didn't load...
_ACTION_ERROR = re.compile(
    r"\b(locator|page|frame|elementHandle|mouse|keyboard)\.(\w+): .*?(Timeout|timeout|Error|error|closed)")
_INFRA_ERROR = re.compile(
    r"(No tests found|net::ERR_|ECONNREFUSED|Cannot find module|Cannot find package|SyntaxError|"
    r"ReferenceError: (test|expect) is not defined|Error: Playwright Test did not expect|"
    r"browserType\.launch|Executable doesn't exist|\[qap\] app not ready|Error: Requiring @playwright/test)")
_STRICT = re.compile(r"strict mode violation")
# An assertion ran and failed: web-first expect (element found with the wrong value, or the expected
# element/state never appeared), generic expect, or a thrown assertion.
_ASSERTION = re.compile(
    r"(Error: expect\(|Timed out \d+ms waiting for expect\(|expect\(.*\)\.\w+\(.*\) failed|AssertionError|"
    r"^\s*Expected:.*\n(?:.*\n){0,3}?\s*Received:)", re.M)


def classify_playwright(exit_code: int, output: str) -> str:
    """'pass' | 'fail' (an assertion ran and failed) | 'error' (the test couldn't do what it meant to:
    a step's locator never resolved, an ambiguous locator, the app didn't load, the spec didn't compile).
    Whichever comes first in the output, the first assertion failure or the first step error, decides."""
    if exit_code == 0 and not _FAILED.search(output):
        return "pass" if _PASSED.search(output) else "error"
    if _INFRA_ERROR.search(output) or _STRICT.search(output):
        return "error"
    action, assertion = _ACTION_ERROR.search(output), _ASSERTION.search(output)
    if assertion and _FAILED.search(output) and (action is None or assertion.start() < action.start()):
        return "fail"
    return "error"


# --------------------------------------------------------------------------- healer guard

def _balanced(text: str, start: int) -> int:
    """Index just past the parenthesised group starting at text[start] == '('; -1 if unbalanced."""
    depth, i, quote = 0, start, ""
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


_EXPECT_START = re.compile(r"\bexpect(\.soft|\.poll)?\s*\(")
_MATCHER = re.compile(r"\s*((?:\.\s*not)?)\s*\.\s*(\w+)\s*\(")


def expect_signatures(src: str) -> Counter:
    """Multiset of (expect kind, negation, matcher, normalised matcher args) for every expect() call.
    The locator inside expect(...) is deliberately left out: the healer may change it."""
    sigs: Counter = Counter()
    for m in _EXPECT_START.finditer(src):
        end = _balanced(src, m.end() - 1)
        if end == -1:
            sigs[("unparsable", m.group(0))] += 1
            continue
        mm = _MATCHER.match(src, end)
        if not mm:
            sigs[(m.group(1) or "", "", "<no matcher>", "")] += 1
            continue
        args_end = _balanced(src, mm.end() - 1)
        args = src[mm.end(): args_end - 1] if args_end != -1 else src[mm.end():]
        sigs[(m.group(1) or "", re.sub(r"\s+", "", mm.group(1)), mm.group(2), re.sub(r"\s+", "", args))] += 1
    return sigs


def playwright_assertions_preserved(before: str, after: str) -> bool:
    """Every expect keeps its matcher, negation and expected value (locators may change), the number
    of expects is unchanged, and any non-expect assertion lines are unchanged."""
    if expect_signatures(before) != expect_signatures(after):
        return False
    strip = lambda s: "\n".join(ln for ln in s.splitlines() if "expect" not in ln)  # noqa: E731
    return assertions_preserved(strip(before), strip(after))


# --------------------------------------------------------------------------- plugin


class WebPlugin(BasePlugin):
    name = "web"
    target_type = "web"
    max_hypotheses_per_feature = 4

    # ------------------------------------------------------------------ config helpers
    @staticmethod
    def opts(project: ProjectConfig) -> dict[str, Any]:
        return dict(project.web or {})

    def base_url(self, project: ProjectConfig) -> str:
        url = self.opts(project).get("base_url")
        if not url:
            raise ValueError("web plugin needs web.base_url in qap.yaml (a local or staging URL, never production)")
        return str(url).rstrip("/")

    def _local(self, project: ProjectConfig) -> bool:
        host = urlparse(self.base_url(project)).hostname or ""
        return host in ("localhost", "127.0.0.1", "0.0.0.0", "::1")

    def _host_app(self, project: ProjectConfig) -> bool:
        """The app runs on this machine (started by the user), not inside the sandbox."""
        return self._local(project) and not self.opts(project).get("start_command")

    def _login(self, project: ProjectConfig) -> dict[str, Any] | None:
        login = self.opts(project).get("login")
        if not login:
            return None
        return {k: v for k, v in dict(login).items() if not k.endswith("_env")} | {"path": login.get("path", "/login")}

    def _prefix(self, project: ProjectConfig) -> str:
        return str(self.opts(project).get("test_data_prefix", DEFAULT_PREFIX))

    def static_root(self, project: ProjectConfig) -> str:
        """Directory served as the site root (for static *.html entry points)."""
        o = self.opts(project)
        if o.get("static_root") is not None:
            return str(o["static_root"]).strip("/")
        m = re.search(r"--directory[ =](\S+)", o.get("start_command") or "")
        return m.group(1).strip("/") if m else ""

    def _ts(self, project: ProjectConfig) -> bool:
        return (project.repo_path / "tsconfig.json").exists()

    # ------------------------------------------------------------------ describe the target
    def detect(self, project: ProjectConfig) -> bool:
        return bool(self.opts(project).get("base_url"))

    def conventions(self, project: ProjectConfig) -> TestConventions:
        o = self.opts(project)
        example = EXAMPLE
        seed = o.get("seed_test")
        if seed and (project.repo_path / seed).is_file():
            example = (project.repo_path / seed).read_text()
        return TestConventions(
            language="typescript" if self._ts(project) else "javascript",
            framework="playwright test",
            test_dir="tests/qap",
            file_suffix=".spec.ts" if self._ts(project) else ".spec.js",
            example=example,
            notes=(f"baseURL is {self.base_url(project)}: use relative paths, e.g. page.goto('/index.html'). "
                   "ES module imports: `import { test, expect } from '@playwright/test'`. Prefer user-facing "
                   "locators (getByRole, getByLabel, getByText, getByTestId) taken from the page snapshot. Use "
                   "web-first assertions (await expect(locator).toHaveText/toHaveCount/toBeVisible); never "
                   "waitForTimeout. One test per file. Start from a fresh page; don't depend on other tests. "
                   "A test may walk through several pages and steps (a user journey) when the hypothesis needs it."
                   + (" Every test starts logged in as a test user. For a logged-out visitor add "
                      "`test.use({ storageState: { cookies: [], origins: [] } })`." if self._login(project) else "")
                   + f" Anything the test creates (records, names, titles, emails) must start with "
                     f"'{self._prefix(project)}' plus a timestamp, so test data is easy to find and delete; "
                     "delete it at the end through the UI when the app allows it."
                   + " For accessibility checks: `await page.addScriptTag({ path: 'node_modules/axe-core/axe.min.js' })` "
                     "then `const r = await page.evaluate(() => axe.run())` and assert on `r.violations`."),
        )

    def hypothesis_notes(self, project: ProjectConfig) -> str:
        return ("This is a web UI tested in a real browser. Besides single-page checks, include multi-step user "
                "journeys that cross pages (create → edit → use → view result; two roles interacting, e.g. a host "
                "and a participant), state that must survive navigation or reload, back/forward behaviour, "
                "double-submits, validation on forms, empty and very long inputs, and what happens on a small "
                "(mobile) screen.")

    def test_command(self, project: ProjectConfig, test_path: str) -> str:
        return f"{PW_CLI} test -c {CONFIG_PATH} {shlex.quote(test_path)}"

    def default_suite_command(self, project: ProjectConfig) -> str:
        return f"{PW_CLI} test -c {CONFIG_PATH}"

    def classify_failure(self, exit_code: int, output: str) -> str:
        return classify_playwright(exit_code, output)

    def support_files(self, project: ProjectConfig) -> dict[str, str]:
        o = self.opts(project)
        match = ["tests/qap/**/*.spec.{js,ts,mjs}"]
        if o.get("seed_test"):
            match.append(str(o["seed_test"]))
        login = self._login(project)
        files = {HELPER_PATH: HELPER_JS.replace("__MAP__", json.dumps(self._host_app(project)))
                 .replace("__LOGIN__", json.dumps(login)).replace("__AUTH__", json.dumps(AUTH_FILE))}
        if login:
            files[SETUP_PATH] = SETUP_JS
        files[CONFIG_PATH] = f"""// Generated by qap for its Playwright specs. Safe to keep or delete.
// The app is already running (started by you, or by the qap sandbox via web.start_command), so there
// is no webServer block. Login (if configured) needs QAP_WEB_USER / QAP_WEB_PASSWORD in the environment.
import {{ defineConfig, devices }} from '@playwright/test';
import {{ fileURLToPath }} from 'node:url';
import {{ launchArgs, LOGIN, AUTH_FILE }} from './qap-browser.mjs';

const root = fileURLToPath(new URL('../..', import.meta.url));

export default defineConfig({{
  testDir: root,
  testMatch: {json.dumps(match)},
  testIgnore: ['**/node_modules/**'],
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 30000,
  expect: {{ timeout: 5000 }},
  reporter: [['line']],
  outputDir: '/tmp/qap-pw-results',
  globalSetup: LOGIN ? fileURLToPath(new URL('./global-setup.mjs', import.meta.url)) : undefined,
  use: {{
    baseURL: {json.dumps(self.base_url(project))},
    storageState: LOGIN ? AUTH_FILE : undefined,
    actionTimeout: 10000,
    navigationTimeout: 20000,
    trace: 'off',
    screenshot: 'off',
    video: 'off',
    launchOptions: {{ args: launchArgs() }},
  }},
  projects: [{{ name: 'chromium', use: {{ ...devices['Desktop Chrome'] }} }}],
}});
"""
        return files

    def sandbox_profile(self, project: ProjectConfig, settings: Any) -> SandboxProfile:
        o = self.opts(project)
        image = o.get("image") or WEB_IMAGE
        prepare, key_files, secrets = None, [], {}
        if (project.repo_path / "package.json").exists():
            from qap.plugins.node import NodePlugin

            node = NodePlugin().sandbox_profile(project, settings)
            prepare, key_files, secrets = node.prepare, node.key_files, node.secret_files
        # Make @playwright/test resolvable from /workspace: reuse the repo's deps when present,
        # adding the image's Playwright packages next to them if the repo doesn't have its own.
        link = (
            "if [ -d /deps/node_modules ]; then ln -sfn /deps/node_modules /workspace/node_modules; "
            "for p in @playwright playwright playwright-core axe-core; do [ -e /deps/node_modules/$p ] || "
            "ln -sfn /opt/pw/node_modules/$p /deps/node_modules/$p; done; "
            "else ln -sfn /opt/pw/node_modules /workspace/node_modules; fi"
        )
        steps = [link]
        if project.sandbox.setup:
            steps.append(project.sandbox.setup)
        if o.get("start_command"):
            ready = self.base_url(project) + "/" + str(o.get("ready_path") or "").lstrip("/")
            steps.append(f"(nohup sh -c {shlex.quote(o['start_command'])} > /tmp/app.log 2>&1 &)")
            steps.append(
                f"for i in $(seq 1 {int(o.get('ready_timeout_s', 60))}); do "
                f"curl -fs -o /dev/null {shlex.quote(ready)} 2>/dev/null && break; sleep 1; done; "
                f"curl -fsS -o /dev/null {shlex.quote(ready)} || "
                f"{{ echo '[qap] app not ready at {ready}'; tail -n 50 /tmp/app.log; exit 97; }}")
        env = {"CI": "1", "PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright"}
        login = o.get("login")
        if login:  # values from qap's .env; passed only to test runs, never to the prepare step
            for key, default, target in (("user_env", "QAP_CRAWL_USER", "QAP_WEB_USER"),
                                         ("password_env", "QAP_CRAWL_PASSWORD", "QAP_WEB_PASSWORD")):
                if os.environ.get(login.get(key, default)):
                    env[target] = os.environ[login.get(key, default)]
        return SandboxProfile(
            base_image=image,
            prepare=prepare,
            key_files=key_files,
            setup=" && ".join(steps),
            env=env,
            # An app on this machine is reached through the Docker host, which needs a network.
            network=project.sandbox.network or not self._local(project) or self._host_app(project),
            secret_files=secrets,
        )

    # ------------------------------------------------------------------ entry points / context
    def static_pages(self, project: ProjectConfig) -> list[EntryPoint]:
        root = project.repo_path / self.static_root(project)
        if not root.is_dir():
            return []
        out = []
        for p in sorted(root.rglob("*.html")):
            rel_parts = p.relative_to(project.repo_path).parts
            if any(part in EXCLUDE for part in rel_parts):
                continue
            url = "/" + str(p.relative_to(root))
            text = p.read_text(errors="replace")
            title = re.search(r"<title>(.*?)</title>", text, re.S | re.I)
            out.append(EntryPoint(name=url, kind="page", file=str(p.relative_to(project.repo_path)), line=1,
                                  doc=(title.group(1).strip() if title else "")))
        return out

    def entry_points(self, ctx: RunContext) -> list[EntryPoint]:
        g = ctx.code_graph()
        eps = [EntryPoint(name=r.path or "/", kind=r.kind, file=r.file, line=r.line,
                          signature=",".join(r.methods)) for r in g.routes if r.kind in ("page", "endpoint", "api")]
        eps += self.static_pages(ctx.project)
        # Client-side handlers behind the pages: helpful when grouping features.
        root = self.static_root(ctx.project)
        for s in g.symbols:
            if s.kind in ("function", "component") and (not root or s.file.startswith(root + "/")) \
                    and not any(part in EXCLUDE for part in Path(s.file).parts):
                eps.append(EntryPoint(name=s.qualname, kind="handler", file=s.file, line=s.line,
                                      signature=s.signature, doc=s.doc[:200]))
        return eps

    def _pages_for(self, ctx: RunContext, feature: Feature | None) -> list[str]:
        pages = []
        for ep in (feature.entry_points if feature else []):
            ep = ep.strip()
            if ep.startswith("/") and "[" not in ep:
                pages.append(ep)
        if not pages:
            statics = self.static_pages(ctx.project)
            index = [p.name for p in statics if p.name.endswith("/index.html")]
            pages = [str(self.opts(ctx.project).get("ready_path") or (index[0] if index else "/"))]
        return list(dict.fromkeys(pages))[:3]

    def page_snapshots(self, ctx: RunContext, pages: list[str]) -> dict[str, str]:
        """{path: aria snapshot + trimmed HTML} for each page, captured in the sandbox. {} on failure."""
        cache: dict[str, str] = ctx.extra.setdefault("web_snapshots", {})
        todo = [p for p in pages if p not in cache]
        if todo:
            script = SNAPSHOT_JS.replace("__BASE__", json.dumps(self.base_url(ctx.project))).replace(
                "__PAGES__", json.dumps(todo))
            try:
                with self._workspace(ctx, {SNAPSHOT_SCRIPT: script}) as tmp:
                    res = ctx.sandbox.run(f"node {SNAPSHOT_SCRIPT}", Path(tmp) / "ws", timeout_s=120)
                m = re.search(r"QAP_SNAPSHOT_BEGIN\n(.*)\nQAP_SNAPSHOT_END", res.output, re.S)
                if res.exit_code == 0 and m:
                    cache.update(json.loads(m.group(1)))
            except Exception:
                return {p: cache[p] for p in pages if p in cache}
        return {p: cache[p] for p in pages if p in cache}

    def extra_test_context(self, ctx: RunContext, hyp: BugHypothesis | None, feature: Feature | None) -> str:
        try:
            snaps = self.page_snapshots(ctx, self._pages_for(ctx, feature))
        except Exception:
            return ""
        return "\n\n".join(f"Page {p} as rendered now:\n{s}" for p, s in snaps.items())

    # ------------------------------------------------------------------ healer
    def repair_test(self, ctx, conv, test: GeneratedTest, output: str) -> GeneratedTest | None:
        from qap.models import TestDraft

        try:
            draft = ctx.llm.structured("repair_test", {"conventions": conv, "test": test, "output": trim(output, 3000)},
                                       TestDraft, run_id=ctx.run_id, stage="04_repair")
        except Exception:
            return None
        if not playwright_assertions_preserved(test.content, draft.content):
            return None  # the healer may change locators only, never what is asserted
        return test.model_copy(update={"content": draft.content})

    # ------------------------------------------------------------------ test generation
    def generate_tests(self, ctx: RunContext, hyps: list[BugHypothesis],
                       features: dict[str, Feature] | None = None) -> list[GeneratedTest]:
        if self.opts(ctx.project).get("use_test_agents") and os.environ.get("QAP_EXECUTOR_ANTHROPIC_API_KEY"):
            produced = self._generate_with_test_agents(ctx, hyps)
            rest = [h for h in hyps if h.id not in {t.hypothesis_id for t in produced}]
            return produced + (super().generate_tests(ctx, rest, features) if rest else [])
        return super().generate_tests(ctx, hyps, features)

    def _generate_with_test_agents(self, ctx: RunContext, hyps: list[BugHypothesis]) -> list[GeneratedTest]:
        """EXPERIMENTAL: Playwright Test Agents (planner → generator) via Claude Code headless in the sandbox.
        Untested without executor credentials. Any hypothesis it doesn't cover falls back to the LLM path."""
        from qap.executors.base import env_allowlist
        from qap.executors.claude_code import ENV_MAP

        conv = self._conv(ctx.project)
        wanted = {h.id: self.test_filename(h.id, _slug(h.title) + conv.file_suffix) for h in hyps}
        brief = "\n".join(f"- {h.id}: {h.title}\n  Why: {h.rationale}\n  Strategy: {h.test_strategy}\n"
                          f"  Write the spec to: {wanted[h.id]}" for h in hyps)
        prompt = (f"The app under test runs at {self.base_url(ctx.project)} (already started). Use the "
                  "playwright-test-planner agent to explore the relevant pages, then the playwright-test-generator "
                  "agent to write ONE spec per hypothesis below, at exactly the given path. Each spec must assert "
                  "the expected (correct) behaviour so it fails if the hypothesised bug exists. Do not fix the app. "
                  f"Do not use the healer.\n\n{brief}")
        out: list[GeneratedTest] = []
        try:
            with self._workspace(ctx, {".qap-agents-prompt.md": prompt}) as tmp:
                ws = Path(tmp) / "ws"
                cmd = ("npx playwright init-agents --loop=claude >/dev/null 2>&1; "
                       "claude -p \"$(cat .qap-agents-prompt.md)\" --dangerously-skip-permissions --max-turns 80")
                ctx.sandbox.run(cmd, ws, env=env_allowlist(ENV_MAP), network=True,
                                timeout_s=int(self.opts(ctx.project).get("agents_timeout_s", 1800)))
                for hid, rel in wanted.items():
                    f = ws / rel
                    if f.is_file():
                        out.append(GeneratedTest(hypothesis_id=hid, path=rel, content=f.read_text(),
                                                 command=self.test_command(ctx.project, rel)))
        except Exception:
            return []
        return out


HELPER_JS = r"""// Generated by qap: browser helpers shared by the Playwright config, login setup and page snapshots.
import { execSync } from 'node:child_process';

export const MAP_LOCALHOST = __MAP__;  // the app runs on the host machine, outside Docker
export const LOGIN = __LOGIN__;
export const AUTH_FILE = __AUTH__;

export function launchArgs() {
  const args = ['--disable-dev-shm-usage'];
  if (MAP_LOCALHOST) {
    // Inside Docker, send localhost to the Docker host; the app still sees requests for localhost.
    try {
      const ip = execSync('getent hosts host.docker.internal', { stdio: ['ignore', 'pipe', 'ignore'] })
        .toString().trim().split(/\s+/)[0];
      if (ip) args.push(`--host-resolver-rules=MAP localhost ${ip}, MAP 127.0.0.1 ${ip}`);
    } catch (e) { /* not in Docker: localhost is already the right machine */ }
  }
  return args;
}

async function firstVisible(page, sels) {
  for (const s of sels) {
    const loc = page.locator(s).first();
    try { if (await loc.isVisible({ timeout: 500 })) return loc; } catch (e) {}
  }
  return null;
}

export async function logIn(page, baseURL) {
  const L = LOGIN;
  const origin = new URL(baseURL).origin;
  await page.goto(origin + L.path, { waitUntil: 'load', timeout: 30000 });
  const user = await firstVisible(page, L.user_selector ? [L.user_selector] :
    ['input[type=email]', 'input[name*=email i]', 'input[id*=email i]', 'input[name*=user i]', 'input[id*=user i]',
     'input[autocomplete=username]', 'input[type=text]']);
  const pass = await firstVisible(page, [L.password_selector || 'input[type=password]']);
  if (!user || !pass) throw new Error('qap login: form not found (set web.login.user_selector / password_selector)');
  if (!process.env.QAP_WEB_USER) throw new Error('qap login: QAP_WEB_USER / QAP_WEB_PASSWORD are not set');
  await user.fill(process.env.QAP_WEB_USER);
  await pass.fill(process.env.QAP_WEB_PASSWORD || '');
  const submit = await firstVisible(page, L.submit_selector ? [L.submit_selector] :
    ['button[type=submit]', 'input[type=submit]', 'form button:not([type=button])',
     'button:has-text("log in")', 'button:has-text("login")', 'button:has-text("sign in")']);
  if (submit) await submit.click(); else await pass.press('Enter');
  await page.waitForURL(u => !u.pathname.startsWith(L.path), { timeout: 30000 });
}
"""

SETUP_JS = r"""// Generated by qap: log in once before the tests and save the session for every test.
import { chromium } from '@playwright/test';
import { launchArgs, logIn, AUTH_FILE } from './qap-browser.mjs';

export default async function globalSetup(config) {
  const baseURL = config.projects[0].use.baseURL;
  const browser = await chromium.launch({ args: launchArgs() });
  try {
    const page = await browser.newPage();
    await logIn(page, baseURL);
    await page.context().storageState({ path: AUTH_FILE });
  } finally {
    await browser.close();
  }
}
"""

SNAPSHOT_JS = r"""// qap: capture aria snapshots + trimmed HTML of pages for test writing.
import { chromium } from '@playwright/test';
import { launchArgs, logIn, LOGIN } from './tests/qap/qap-browser.mjs';

const base = __BASE__;
const pages = __PAGES__;
const out = {};
const browser = await chromium.launch({ args: launchArgs() });
try {
  const page = await browser.newPage();
  if (LOGIN) { try { await logIn(page, base); } catch (e) { out['(login)'] = String(e).slice(0, 300); } }
  for (const p of pages) {
    try {
      await page.goto(base + p, { waitUntil: 'load', timeout: 20000 });
      let aria = '';
      try { aria = await page.locator('body').ariaSnapshot({ timeout: 5000 }); } catch (e) { aria = String(e); }
      let html = await page.evaluate(() => {
        const c = document.body.cloneNode(true);
        c.querySelectorAll('script,style,svg,noscript').forEach((n) => n.remove());
        return c.outerHTML;
      });
      html = html.replace(/\s+/g, ' ').slice(0, 6000);
      out[p] = `ARIA snapshot:\n${aria.slice(0, 6000)}\n\nHTML (trimmed):\n${html}`;
    } catch (e) {
      out[p] = `(could not load: ${String(e).slice(0, 300)})`;
    }
  }
} finally {
  await browser.close();
}
console.log('QAP_SNAPSHOT_BEGIN\n' + JSON.stringify(out) + '\nQAP_SNAPSHOT_END');
"""
