"""`crawl` bug source: open every page of a running web app in a real browser and turn what
goes wrong into bug reports for the right lane. Works for any web app.

Checks (all on by default; turn one off with `checks: {perf: false}`):
  errors    uncaught exceptions, console errors, failed requests, 5xx, 4xx pages
  layout    at each viewport: page wider than the screen, overlapping buttons/links/inputs,
            broken images, cut-off text
  a11y      axe-core: serious/critical accessibility problems, including low colour contrast
  perf      page timings (load, LCP, layout shift), JS size, huge images, request count,
            plus Lighthouse performance and best-practice audits on the first few pages
  security  secrets or admin tokens in the JS sent to the browser, pages that open without
            login, mixed content; headers and cookie flags (only for non-localhost URLs)

qap.yaml:

    bug_sources:
      - type: crawl
        base_url: http://localhost:3000      # a running instance you started (local/staging, never production)
        routes: auto                         # auto (from the code graph) | [/, /about, ...]
        follow_links: true                   # also visit same-site links found on pages
        max_pages: 60
        login:                               # optional
          path: /login
          user_env: QAP_CRAWL_USER           # names of .env variables, never the values
          password_env: QAP_CRAWL_PASSWORD
          # user_selector / password_selector / submit_selector: only if auto-detection fails
        exclude: [logout, signout]           # added to the built-in list of risky words
        ignore: ["ResizeObserver loop"]      # error messages to ignore (substring)
        checks: {errors: true, layout: true, a11y: true, perf: true, security: true}
        viewports: {desktop: [1280, 800], mobile: [390, 844]}
        perf: {lcp_ms: 4000, load_ms: 6000, cls: 0.25, js_kb: 3000, image_kb: 800, requests: 200,
               lighthouse_pages: 5}          # 0 turns Lighthouse off
        security: {headers: auto, protected: auto}   # headers: auto = only for non-localhost URLs
        limit: 40                            # max reports

The browser runs in the qap-sandbox-web image (Playwright + axe-core + Lighthouse). For a
localhost URL the browser maps `localhost` to the Docker host, so the app still sees requests
for `localhost` (no "host not allowed" or CORS surprises). Only page loads happen: nothing is
clicked and nothing is submitted (except the login form). Speed numbers from a dev server are
much slower than production; point base_url at a production build for meaningful perf checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from qap import progress
from qap.models import BugReport

WEB_IMAGE = "qap-sandbox-web:latest"
# Never visit pages whose path contains these words: visiting them can change state.
RISKY = ["logout", "log-out", "signout", "sign-out", "delete", "remove", "destroy", "unsubscribe", "deactivate"]
NOISE = ["favicon.ico", "Download the React DevTools", "[Fast Refresh]", "webpack-hmr", "[HMR]",
         "net::ERR_ABORTED"]

CRAWL_JS = r"""
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execSync } = require('child_process');
const { chromium } = require('@playwright/test');
const cfg = JSON.parse(fs.readFileSync('crawl.json', 'utf8'));
const C = cfg.checks;
const out = { login: null, pages: [], lighthouse: [], auth: [], secrets: [] };
const save = () => fs.writeFileSync('crawl-result.json', JSON.stringify(out, null, 1));
const origin = new URL(cfg.base_url).origin;
const risky = p => cfg.exclude.some(w => p.toLowerCase().includes(w));

// localhost means the host machine: map it to the Docker host inside Chromium only, so the
// app still receives requests for `localhost` (Host header, CORS, cookies stay as configured).
function launchArgs() {
  const args = ['--disable-dev-shm-usage'];
  if (cfg.map_localhost) {
    try {
      const ip = execSync('getent hosts host.docker.internal').toString().trim().split(/\s+/)[0];
      if (ip) args.push(`--host-resolver-rules=MAP localhost ${ip}, MAP 127.0.0.1 ${ip}`);
    } catch (e) {}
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

async function logIn(page) {
  const L = cfg.login;
  await page.goto(origin + L.path, { waitUntil: 'load', timeout: cfg.timeout_ms });
  const user = await firstVisible(page, L.user_selector ? [L.user_selector] :
    ['input[type=email]', 'input[name*=email i]', 'input[id*=email i]', 'input[name*=user i]', 'input[id*=user i]',
     'input[autocomplete=username]', 'input[type=text]']);
  const pass = await firstVisible(page, [L.password_selector || 'input[type=password]']);
  if (!user || !pass) throw new Error('login form not found (set login.user_selector / password_selector)');
  await user.fill(process.env.QAP_CRAWL_USER || '');
  await pass.fill(process.env.QAP_CRAWL_PASSWORD || '');
  const submit = await firstVisible(page, L.submit_selector ? [L.submit_selector] :
    ['button[type=submit]', 'input[type=submit]', 'form button:not([type=button])',
     'button:has-text("log in")', 'button:has-text("login")', 'button:has-text("sign in")']);
  if (submit) await submit.click(); else await pass.press('Enter');
  await page.waitForURL(u => !u.pathname.startsWith(L.path), { timeout: cfg.timeout_ms });
}

// ---------------------------------------------------------------- in-page checks
const LAYOUT_FN = () => {
  const W = window.innerWidth, out = [];
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity !== 0; };
  const desc = el => { let d = el.tagName.toLowerCase(); if (el.id) d += '#' + el.id;
    const c = (typeof el.className === 'string' ? el.className : '').trim().split(/\s+/).filter(Boolean).slice(0, 2);
    if (c.length) d += '.' + c.join('.'); const t = (el.innerText || el.getAttribute('aria-label') || el.alt || '').trim();
    return t ? `${d} "${t.slice(0, 40)}"` : d; };
  const sw = document.documentElement.scrollWidth;
  if (sw > W + 2) {
    const wide = [...document.body.querySelectorAll('*')].filter(e => vis(e) && e.getBoundingClientRect().right > W + 2)
      .filter(e => !e.parentElement || e.parentElement.getBoundingClientRect().right <= W + 2).slice(0, 3).map(desc);
    out.push({ kind: 'overflow', detail: `page is ${sw}px wide in a ${W}px window`, elements: wide });
  }
  const broken = [...document.images].filter(i => i.complete && i.naturalWidth === 0 && (i.currentSrc || i.src) && vis(i));
  if (broken.length) out.push({ kind: 'broken_image', detail: `${broken.length} image(s) failed to load`,
    elements: broken.slice(0, 3).map(i => (i.currentSrc || i.src).replace(location.origin, '')) });
  const ui = [...document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,[role=button]')]
    .filter(vis).slice(0, 250);
  const pairs = [];
  for (let i = 0; i < ui.length && pairs.length < 3; i++) for (let j = i + 1; j < ui.length && pairs.length < 3; j++) {
    const a = ui[i], b = ui[j]; if (a.contains(b) || b.contains(a)) continue;
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    const w = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left), h = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
    if (w <= 0 || h <= 0) continue;
    const small = Math.min(ra.width * ra.height, rb.width * rb.height);
    if (small > 0 && (w * h) / small > 0.3) pairs.push(`${desc(a)} overlaps ${desc(b)}`);
  }
  if (pairs.length) out.push({ kind: 'overlap', detail: 'clickable elements overlap', elements: pairs });
  const clipped = [];
  for (const el of document.body.querySelectorAll('*')) {
    if (clipped.length >= 3) break;
    if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim().length > 2) || !vis(el)) continue;
    const s = getComputedStyle(el);
    if (!/(hidden|clip)/.test(s.overflow + s.overflowX + s.overflowY) || s.textOverflow === 'ellipsis') continue;
    if (el.scrollWidth > el.clientWidth + 2 || el.scrollHeight > el.clientHeight + 4) clipped.push(desc(el));
  }
  if (clipped.length) out.push({ kind: 'clipped_text', detail: 'text is cut off by its box', elements: clipped });
  return out;
};

const PERF_FN = () => new Promise(res => {
  let lcp = 0, cls = 0;
  try { new PerformanceObserver(l => { for (const e of l.getEntries()) lcp = e.startTime; })
    .observe({ type: 'largest-contentful-paint', buffered: true }); } catch (e) {}
  try { new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) cls += e.value; })
    .observe({ type: 'layout-shift', buffered: true }); } catch (e) {}
  setTimeout(() => {
    const nav = performance.getEntriesByType('navigation')[0] || {};
    const rs = performance.getEntriesByType('resource');
    const size = r => r.transferSize || r.encodedBodySize || 0;
    const js = rs.filter(r => r.initiatorType === 'script' || /\.m?js(\?|$)/.test(r.name)).reduce((a, r) => a + size(r), 0);
    const imgs = rs.filter(r => r.initiatorType === 'img' || /\.(png|jpe?g|gif|webp|avif|svg)(\?|$)/i.test(r.name))
      .map(r => ({ url: r.name.replace(location.origin, ''), kb: Math.round(size(r) / 1024) })).sort((a, b) => b.kb - a.kb);
    res({ load_ms: Math.round(nav.loadEventEnd || 0), ttfb_ms: Math.round(nav.responseStart || 0),
          lcp_ms: Math.round(lcp), cls: Math.round(cls * 1000) / 1000, js_kb: Math.round(js / 1024),
          requests: rs.length + 1, images: imgs.slice(0, 3) });
  }, 300);
});

// Tokens/keys that must never reach a browser. JWTs are decoded: anon/public keys are fine,
// service_role/admin tokens are not.
const SECRET_RES = [
  ['private_key', /-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----/],
  ['aws_access_key', /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/],
  ['stripe_secret_key', /\bsk_live_[0-9a-zA-Z]{20,}\b/],
  ['github_token', /\bgh[pousr]_[A-Za-z0-9]{36,}\b/],
  ['slack_token', /\bxox[baprs]-[A-Za-z0-9-]{20,}\b/],
  ['google_service_account', /"type"\s*:\s*"service_account"/],
];
function scanSecrets(text, where) {
  const found = [];
  for (const [kind, re] of SECRET_RES) if (re.test(text)) found.push({ kind, where });
  const jwts = text.match(/eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g) || [];
  for (const t of new Set(jwts)) {
    try {
      const body = JSON.parse(Buffer.from(t.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'), 'base64').toString());
      const role = String(body.role || body['https://hasura.io/jwt/claims']?.['x-hasura-default-role'] || '');
      if (/^(service_role|admin|supabase_admin|superuser|root)$/i.test(role))
        found.push({ kind: 'admin_token', where, detail: `JWT with role "${role}" (${t.slice(0, 12)}…redacted)` });
    } catch (e) {}
  }
  return found;
}

(async () => {
  const args = launchArgs();
  const port = 9300 + Math.floor(Math.random() * 500);
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'qap-profile-'));
  const lhOn = C.perf && cfg.perf.lighthouse_pages > 0;
  const context = await chromium.launchPersistentContext(profile, {
    args: lhOn ? [...args, `--remote-debugging-port=${port}`] : args, ignoreHTTPSErrors: true,
    viewport: { width: cfg.viewports.desktop[0], height: cfg.viewports.desktop[1] } });
  const page = context.pages()[0] || await context.newPage();
  let errors = [], requests = [];
  const scanned = new Set();
  page.on('console', m => { if (m.type() === 'error') errors.push({ kind: 'console', message: m.text(),
    url: (m.location() || {}).url || '' }); });
  page.on('pageerror', e => errors.push({ kind: 'exception', message: String(e.message || e), stack: String(e.stack || '') }));
  page.on('requestfailed', r => errors.push({ kind: 'request_failed', message: `${r.method()} ${r.url()} failed: ${(r.failure() || {}).errorText || ''}`, url: r.url() }));
  page.on('request', r => requests.push(r.url()));
  page.on('response', async r => {
    if (r.status() >= 500) errors.push({ kind: 'http_5xx', message: `${r.request().method()} ${r.url()} returned ${r.status()}`, url: r.url() });
    if (!C.security) return;
    const ct = (r.headers()['content-type'] || '');
    const u = r.url().split('?')[0];
    if (!/javascript|ecmascript/.test(ct) || scanned.has(u) || !u.startsWith(origin)) return;
    scanned.add(u);
    try { const body = await r.text(); if (body.length < 8e6) out.secrets.push(...scanSecrets(body, u.replace(origin, ''))); } catch (e) {}
  });

  if (cfg.login) {
    try { await logIn(page); out.login = { ok: true, landed: page.url() }; }
    catch (e) { out.login = { ok: false, error: String(e.message || e).split('\n')[0] }; }
    errors = [];
  }

  const queue = [...cfg.routes];
  const seen = new Set();
  while (queue.length && out.pages.length < cfg.max_pages) {
    const route = queue.shift();
    if (seen.has(route) || risky(route)) continue;
    seen.add(route);
    errors = []; requests = [];
    const pg = { route, status: null, final: null, nav_error: null, errors: [], layout: [], a11y: [], perf: null,
                 headers: null, cookies: [], insecure_requests: [] };
    try {
      const resp = await page.goto(origin + route, { waitUntil: 'load', timeout: cfg.timeout_ms });
      pg.status = resp ? resp.status() : null;
      if (resp && C.security) pg.headers = resp.headers();
      try { await page.waitForLoadState('networkidle', { timeout: cfg.settle_ms }); } catch (e) {}
      await page.waitForTimeout(800);
      pg.final = new URL(page.url()).pathname;
      if (cfg.follow_links) {
        const links = await page.$$eval('a[href]', as => as.map(a => a.href));
        for (const h of links) {
          try { const u = new URL(h); if (u.origin === origin && !u.hash) {
            const p = u.pathname.replace(/\/$/, '') || '/'; if (!seen.has(p) && !queue.includes(p)) queue.push(p); } } catch (e) {}
        }
      }
      if (C.perf) { try { pg.perf = await page.evaluate(PERF_FN); } catch (e) {} }
      if (C.security) {
        try { out.secrets.push(...scanSecrets(await page.content(), route + ' (HTML)')); } catch (e) {}
        try { pg.cookies = (await context.cookies(origin)).map(c => ({ name: c.name, httpOnly: c.httpOnly,
          secure: c.secure, sameSite: c.sameSite })); } catch (e) {}
        if (origin.startsWith('https:')) pg.insecure_requests = requests.filter(u => u.startsWith('http:')).slice(0, 5);
      }
      if (C.a11y) {
        try {
          await page.addScriptTag({ content: fs.readFileSync(cfg.axe_path, 'utf8') });
          const res = await page.evaluate(async () => (await window.axe.run(document, { resultTypes: ['violations'] }))
            .violations.map(v => ({ id: v.id, impact: v.impact, help: v.help, url: v.helpUrl,
              nodes: v.nodes.slice(0, 3).map(n => ({ target: n.target.join(' '), summary: (n.failureSummary || '').slice(0, 300) })) })));
          pg.a11y = res.filter(v => cfg.a11y_impacts.includes(v.impact));
        } catch (e) {}
      }
      if (C.layout) {
        for (const [name, [w, h]] of Object.entries(cfg.viewports)) {
          try {
            await page.setViewportSize({ width: w, height: h });
            await page.waitForTimeout(300);
            for (const issue of await page.evaluate(LAYOUT_FN)) pg.layout.push({ ...issue, viewport: name, size: `${w}x${h}` });
          } catch (e) {}
        }
        await page.setViewportSize({ width: cfg.viewports.desktop[0], height: cfg.viewports.desktop[1] });
      }
    } catch (e) { pg.nav_error = String(e.message || e).split('\n')[0]; }
    pg.errors = errors;
    out.pages.push(pg);
    save();
  }

  // Lighthouse on the first few pages that loaded, in the same (logged-in) browser.
  if (lhOn) {
    let lighthouse = null;
    try {
      const dir = '/opt/pw/node_modules/lighthouse';
      const pkg = JSON.parse(fs.readFileSync(dir + '/package.json', 'utf8'));
      const ex = pkg.exports && (typeof pkg.exports === 'string' ? pkg.exports : (pkg.exports['.']?.import || pkg.exports['.']?.default || pkg.exports['.']));
      lighthouse = (await import(require('url').pathToFileURL(path.join(dir, typeof ex === 'string' ? ex : (pkg.main || 'core/index.js'))).href)).default;
    } catch (e) { out.lighthouse_error = String(e.message || e).split('\n')[0]; }
    const targets = out.pages.filter(p => !p.nav_error && (p.status || 0) < 400 && p.final === (p.route === '/' ? '/' : p.route))
      .slice(0, cfg.perf.lighthouse_pages);
    for (const t of lighthouse ? targets : []) {
      try {
        const r = await lighthouse(origin + t.route, { port, output: 'json', logLevel: 'error' }, {
          extends: 'lighthouse:default',
          settings: { onlyCategories: ['performance', 'best-practices'], formFactor: 'desktop', screenEmulation: { disabled: true },
                      throttlingMethod: 'provided', disableStorageReset: true } });
        const lhr = r.lhr;
        const failing = Object.values(lhr.audits).filter(a => a.score !== null && a.score < cfg.perf.lighthouse_min_score &&
          ['binary', 'numeric', 'metricSavings'].includes(a.scoreDisplayMode))
          .map(a => ({ id: a.id, title: a.title, score: a.score, value: a.displayValue || '' }));
        out.lighthouse.push({ route: t.route, scores: Object.fromEntries(Object.entries(lhr.categories).map(([k, c]) => [k, c.score])),
                              failing });
      } catch (e) { out.lighthouse.push({ route: t.route, error: String(e.message || e).split('\n')[0] }); }
      save();
    }
  }
  await context.close();

  // Pages that should need login but open without it (fresh browser, no session).
  if (C.security && cfg.login && out.login && out.login.ok) {
    const browser = await chromium.launch({ args });
    const anon = await (await browser.newContext({ ignoreHTTPSErrors: true })).newPage();
    for (const p of out.pages.filter(p => !p.nav_error && (p.status || 0) < 400 && p.route !== cfg.login.path)) {
      try {
        const resp = await anon.goto(origin + p.route, { waitUntil: 'load', timeout: cfg.timeout_ms });
        try { await anon.waitForLoadState('networkidle', { timeout: cfg.settle_ms }); } catch (e) {}
        await anon.waitForTimeout(800);
        const final = new URL(anon.url()).pathname;
        const loginForm = await anon.locator('input[type=password]').first().isVisible().catch(() => false);
        out.auth.push({ route: p.route, logged_in_final: p.final, final, status: resp ? resp.status() : null,
                        blocked: final.startsWith(cfg.login.path) || loginForm || (resp && [401, 403].includes(resp.status())) });
      } catch (e) {}
    }
    await browser.close();
  }
  save();
})().catch(e => { out.fatal = String(e && e.stack || e); save(); process.exit(1); });
"""


def docker_url(url: str) -> str:
    """localhost/127.0.0.1 means the host machine, which a container reaches as host.docker.internal."""
    u = urlparse(url)
    if u.hostname in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        netloc = "host.docker.internal" + (f":{u.port}" if u.port else "")
        return urlunparse(u._replace(netloc=netloc))
    return url


def auto_routes(graph: Any) -> list[str]:
    """Concrete page routes from the code graph; dynamic segments ([id], :id, {id}) are skipped."""
    out: list[str] = []
    for r in getattr(graph, "routes", []) or []:
        if r.kind not in ("page", "endpoint") or (r.kind == "endpoint" and "GET" not in (r.methods or ["GET"])):
            continue
        p = r.path or "/"
        if re.search(r"\[|\{|/:", p) or p in out:
            continue
        out.append(p)
    return sorted(out, key=lambda p: (p.count("/"), p)) or ["/"]


def _norm(msg: str) -> str:
    """Group the same error across pages: drop numbers, ids, query strings and hosts."""
    m = re.sub(r"https?://[^/\s]+", "", msg)
    m = re.sub(r"\?[^\s]*", "", m)
    m = re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", m)
    return m.strip()[:300]


KIND_LABEL = {"console": "Console error", "exception": "Uncaught exception", "request_failed": "Request failed",
              "http_5xx": "Server error", "page_status": "Page error", "navigation": "Page failed to load"}


DEFAULT_CHECKS = {"errors": True, "layout": True, "a11y": True, "perf": True, "security": True}
DEFAULT_VIEWPORTS = {"desktop": [1280, 800], "mobile": [390, 844]}
DEFAULT_PERF = {"lcp_ms": 4000, "load_ms": 6000, "cls": 0.25, "js_kb": 3000, "image_kb": 800, "requests": 200,
                "lighthouse_pages": 5, "lighthouse_min_score": 0.5}
AXE_PATH = "/opt/pw/node_modules/axe-core/axe.min.js"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1")


def _is_local(url: str) -> bool:
    return (urlparse(url).hostname or "") in LOCAL_HOSTS


def _checks(opts: dict[str, Any]) -> dict[str, bool]:
    c = opts.get("checks")
    if isinstance(c, list):  # checks: [errors, layout]
        return {k: k in c for k in DEFAULT_CHECKS}
    return {**DEFAULT_CHECKS, **{k: bool(v) for k, v in (c or {}).items()}}


def _rid(prefix: str, key: str) -> str:
    return f"{prefix}-" + hashlib.sha1(key.encode()).hexdigest()[:8]


def _steps(base_url: str, opts: dict[str, Any], login: Any, page: str, viewport: str = "") -> list[str]:
    steps = [f"1. Start the app at {base_url}."]
    if login:
        steps.append(f"2. Log in at {opts.get('login', {}).get('path', '/login')} with a test account.")
    size = f" in a {viewport} browser window" if viewport else ""
    steps.append(f"{len(steps) + 1}. Open {page}{size} and wait for the page to finish loading.")
    return steps


def _make(prefix: str, key: str, title: str, origin: str, steps: list[str], actual: list[str], expected: str,
          pages: list[str], check: str, source: str) -> BugReport:
    body = "\n".join([
        f"Found automatically by qap's page crawler ({origin}).", "",
        "## Steps to reproduce", *steps, "",
        "## Actual", *actual, "",
        "## Expected", expected, "",
        f"## Pages affected ({len(pages)})", *[f"- {r}" for r in pages[:30]], "",
        "## How a test can check this", check,
    ])
    return BugReport(id=_rid(prefix, key), title=title[:200], body=body, source=source)


def _more(pages: list[str]) -> str:
    return f" (+{len(pages) - 1} more pages)" if len(pages) > 1 else ""


def error_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    ignore = NOISE + list(opts.get("ignore") or [])
    host = urlparse(base_url).netloc
    hosts = {host, urlparse(docker_url(base_url)).netloc}
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for pg in result.get("pages", []):
        errs = list(pg.get("errors") or [])
        if pg.get("nav_error"):
            errs.append({"kind": "navigation", "message": pg["nav_error"]})
        elif (pg.get("status") or 0) >= 400:
            errs.append({"kind": "page_status", "message": f"GET {pg['route']} returned {pg['status']}"})
        for e in errs:
            msg = e.get("message", "")
            if any(n.lower() in msg.lower() for n in ignore):
                continue
            # failed/5xx requests to other sites (analytics, CDNs) are not this app's bugs
            if e["kind"] in ("request_failed", "http_5xx") and opts.get("same_origin_only", True) \
                    and urlparse(e.get("url", "")).netloc not in ("", *hosts):
                continue
            key = (e["kind"], _norm(msg))
            g = groups.setdefault(key, {"kind": e["kind"], "message": msg, "stack": e.get("stack", ""),
                                        "routes": [], "count": 0})
            g["count"] += 1
            if pg["route"] not in g["routes"]:
                g["routes"].append(pg["route"])
    reports = []
    login = result.get("login")
    for (kind, norm), g in sorted(groups.items(), key=lambda kv: (-len(kv[1]["routes"]), kv[0])):
        first, label = g["routes"][0], KIND_LABEL.get(kind, kind)
        reports.append(_make(
            "CRAWL", f"{kind}|{norm}", f"{label} on {first}{_more(g['routes'])}: {g['message'][:100]}",
            "a real browser, no clicks", _steps(base_url, opts, login, first),
            [f"{label}:", "```", g["message"][:2000], "```",
             *(["Stack:", "```", g["stack"][:3000], "```"] if g["stack"] else [])],
            "The page loads without errors.", g["routes"],
            "Open the page and collect `pageerror` / console errors / failed responses; expect none.",
            f"crawl:{first}"))
    return reports


LAYOUT_LABEL = {"overflow": "Page is wider than the screen", "overlap": "Buttons or links overlap",
                "broken_image": "Broken image", "clipped_text": "Text is cut off"}
LAYOUT_CHECK = {
    "overflow": "Set the viewport size, open the page, then expect "
                "`document.documentElement.scrollWidth <= window.innerWidth`.",
    "overlap": "Set the viewport size, open the page, take the two elements' boundingBox() and expect they don't intersect.",
    "broken_image": "Open the page and expect every visible <img> to have `naturalWidth > 0`.",
    "clipped_text": "Set the viewport size, open the page and expect the element's scrollWidth <= clientWidth "
                    "(and scrollHeight <= clientHeight).",
}


def layout_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for pg in result.get("pages", []):
        for it in pg.get("layout") or []:
            g = groups.setdefault((it["kind"], it["viewport"]), {"size": it.get("size", ""), "pages": [], "examples": []})
            if pg["route"] not in g["pages"]:
                g["pages"].append(pg["route"])
                g["examples"].append(f"- {pg['route']}: {it.get('detail', '')}"
                                     + "".join(f"\n  - {e}" for e in (it.get("elements") or [])[:3]))
    out = []
    for (kind, vp), g in sorted(groups.items(), key=lambda kv: -len(kv[1]["pages"])):
        first = g["pages"][0]
        out.append(_make(
            "LAYOUT", f"{kind}|{vp}", f"{LAYOUT_LABEL.get(kind, kind)} on {vp} ({g['size']}): {first}{_more(g['pages'])}",
            f"layout check at {vp} size {g['size']}", _steps(base_url, opts, result.get("login"), first, g["size"]),
            g["examples"][:10], "The page fits the window and every element is fully visible and usable.",
            g["pages"], LAYOUT_CHECK.get(kind, ""), f"crawl-layout:{first}"))
    return out


def a11y_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    groups: dict[str, dict[str, Any]] = {}
    for pg in result.get("pages", []):
        for v in pg.get("a11y") or []:
            g = groups.setdefault(v["id"], {"v": v, "pages": []})
            if pg["route"] not in g["pages"]:
                g["pages"].append(pg["route"])
    out = []
    order = {"critical": 0, "serious": 1}
    for rule, g in sorted(groups.items(), key=lambda kv: (order.get(kv[1]["v"].get("impact"), 2), -len(kv[1]["pages"]))):
        v, first = g["v"], g["pages"][0]
        nodes = [f"- `{n['target']}`: {n['summary']}".replace("\n", " ") for n in v.get("nodes", [])]
        out.append(_make(
            "A11Y", rule, f"Accessibility ({v.get('impact')}): {v.get('help', rule)} on {first}{_more(g['pages'])}",
            "axe-core accessibility check", _steps(base_url, opts, result.get("login"), first),
            [f"axe rule `{rule}` ({v.get('impact')}): {v.get('help', '')}", f"Rule details: {v.get('url', '')}",
             "Examples:", *nodes],
            "No serious or critical accessibility problems (WCAG 2 A/AA).", g["pages"],
            f"Open the page, inject axe-core (`await page.addScriptTag({{ path: 'node_modules/axe-core/axe.min.js' }})`), "
            f"run `await page.evaluate(() => axe.run())` and expect no `{rule}` violations.",
            f"crawl-a11y:{first}"))
    return out


PERF_LABEL = {"load_ms": ("Slow page load", "ms"), "lcp_ms": ("Slow largest paint (LCP)", "ms"),
              "cls": ("Layout shifts while loading (CLS)", ""), "js_kb": ("Too much JavaScript", " KB"),
              "requests": ("Too many requests", "")}


def perf_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    th = {**DEFAULT_PERF, **(opts.get("perf") or {})}
    out = []
    dev_note = (" Measured against a local dev server, which is slower than production." if _is_local(base_url) else "")
    for metric, (label, unit) in PERF_LABEL.items():
        hits = [(pg["route"], pg["perf"][metric]) for pg in result.get("pages", [])
                if pg.get("perf") and (pg["perf"].get(metric) or 0) > th[metric]]
        if not hits:
            continue
        hits.sort(key=lambda h: -h[1])
        pages = [h[0] for h in hits]
        out.append(_make(
            "PERF", metric, f"{label} on {pages[0]}{_more(pages)}: {hits[0][1]}{unit} (limit {th[metric]}{unit})",
            "page timing check" + dev_note, _steps(base_url, opts, result.get("login"), pages[0]),
            [f"- {r}: {v}{unit}" for r, v in hits[:15]], f"{label.split(' (')[0]} stays under {th[metric]}{unit}.",
            pages, f"Open the page and read the metric with the Performance API (navigation/resource entries, "
                   f"PerformanceObserver for largest-contentful-paint / layout-shift with buffered: true); "
                   f"expect {metric} <= {th[metric]}. Run it 3 times; it must be over the limit every time.",
            f"crawl-perf:{pages[0]}"))
    big: dict[str, list[tuple[str, int]]] = {}
    for pg in result.get("pages", []):
        for im in (pg.get("perf") or {}).get("images") or []:
            if im["kb"] > th["image_kb"]:
                big.setdefault(im["url"], []).append((pg["route"], im["kb"]))
    for url, hits in big.items():
        pages = [h[0] for h in hits]
        out.append(_make(
            "PERF", f"image|{_norm(url)}", f"Huge image ({hits[0][1]} KB): {url[:80]}", "page timing check",
            _steps(base_url, opts, result.get("login"), pages[0]), [f"`{url}` is {hits[0][1]} KB."],
            f"Images stay under {th['image_kb']} KB.", pages,
            "Open the page and check the image's resource entry (transferSize/encodedBodySize).", f"crawl-perf:{pages[0]}"))
    audits: dict[str, dict[str, Any]] = {}
    for lh in result.get("lighthouse") or []:
        for a in lh.get("failing") or []:
            g = audits.setdefault(a["id"], {"a": a, "pages": []})
            g["pages"].append(f"{lh['route']}" + (f" ({a['value']})" if a.get("value") else ""))
    for aid, g in audits.items():
        a = g["a"]
        pages = [x.split(" (")[0] for x in g["pages"]]
        out.append(_make(
            "PERF", f"lh|{aid}", f"Lighthouse: {a['title']} on {pages[0]}{_more(pages)}",
            "Lighthouse audit" + dev_note, _steps(base_url, opts, result.get("login"), pages[0]),
            [f"Lighthouse audit `{aid}` scored {a['score']}" + (f": {a['value']}" if a.get("value") else ""),
             *[f"- {x}" for x in g["pages"]]],
            "The audit passes (score >= 0.5).", pages,
            "Write a Playwright test that measures what this audit measures on the page (for example request sizes, "
            "render-blocking resources or console errors) and asserts it is within the limit.",
            f"crawl-perf:{pages[0]}"))
    return out


SEC_HEADERS = {
    "content-security-policy": "Content-Security-Policy (limits what scripts may run; main XSS defence)",
    "x-content-type-options": "X-Content-Type-Options: nosniff",
    "frame-protection": "X-Frame-Options or CSP frame-ancestors (stops clickjacking)",
    "strict-transport-security": "Strict-Transport-Security (forces HTTPS)",
}
SECRET_LABEL = {"admin_token": "Admin/service token", "private_key": "Private key", "aws_access_key": "AWS access key",
                "stripe_secret_key": "Stripe secret key", "github_token": "GitHub token", "slack_token": "Slack token",
                "google_service_account": "Google service-account key"}


def _protected(result: dict[str, Any], opts: dict[str, Any]) -> list[str]:
    conf = (opts.get("security") or {}).get("protected", "auto")
    if isinstance(conf, list):
        return [str(x).rstrip("/") or "/" for x in conf]
    prefixes = []
    for a in result.get("auth") or []:
        if a.get("blocked"):
            seg = "/" + a["route"].strip("/").split("/")[0] if a["route"].strip("/") else "/"
            if seg not in prefixes:
                prefixes.append(seg)
    return prefixes


def security_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    out: list[BugReport] = []
    login = result.get("login")
    sec = opts.get("security") or {}
    # 1. secrets / admin tokens shipped to the browser
    seen: set[str] = set()
    for s in result.get("secrets") or []:
        key = f"{s['kind']}|{_norm(s['where'])}"
        if key in seen:
            continue
        seen.add(key)
        label = SECRET_LABEL.get(s["kind"], s["kind"])
        out.append(_make(
            "SEC", f"secret|{key}", f"{label} exposed to the browser in {s['where'][:80]}", "security check",
            _steps(base_url, opts, login, "/"),
            [f"{label} found in `{s['where']}`." + (f" {s['detail']}" if s.get("detail") else ""),
             "Anyone can read it with the browser's developer tools."],
            "No secrets or admin tokens in anything sent to the browser.", [s["where"]],
            "Fetch the file (or page) and expect it not to contain the token pattern (do not put the secret itself "
            "in the test; match the pattern or the decoded JWT role).", f"crawl-security:{s['where']}"))
    # 2. pages that open without login
    prot = _protected(result, opts)
    def under(route: str) -> bool:
        return any(p == "/" or route == p or route.startswith(p + "/") for p in prot)
    for a in result.get("auth") or []:
        if not a.get("blocked") and under(a["route"]) and (a.get("status") or 200) < 400 \
                and a.get("final") == a.get("logged_in_final"):
            out.append(_make(
                "SEC", f"auth|{_norm(a['route'])}", f"Page opens without login: {a['route']}", "security check",
                [f"1. Start the app at {base_url}.", "2. In a fresh browser (not logged in), open "
                 f"{a['route']} and wait for it to load."],
                [f"The page stayed on {a['final']} with no login form and status {a.get('status')}, although other "
                 f"pages under {', '.join(prot)} send visitors to the login page."],
                "Visitors who are not logged in are sent to the login page (or get 401/403).", [a["route"]],
                "In a new browser context with no session, open the page and expect a redirect to the login page, "
                "a visible password field or a 401/403 response.", f"crawl-security:{a['route']}"))
    # 3. mixed content
    mixed = [(pg["route"], u) for pg in result.get("pages", []) for u in pg.get("insecure_requests") or []]
    if mixed:
        pages = sorted({m[0] for m in mixed})
        out.append(_make(
            "SEC", "mixed-content", f"HTTPS page loads insecure http:// resources: {pages[0]}{_more(pages)}",
            "security check", _steps(base_url, opts, login, pages[0]), [f"- {r}: {u}" for r, u in mixed[:10]],
            "An HTTPS page only loads HTTPS resources.", pages,
            "Open the page, record requests and expect none start with http://.", f"crawl-security:{pages[0]}"))
    # 4. headers and cookies: meaningless on a local dev server, so only for real hosts unless asked
    want = sec.get("headers", "auto")
    if want is True or (want == "auto" and not _is_local(base_url)):
        https = base_url.startswith("https:")
        missing: dict[str, list[str]] = {}
        for pg in result.get("pages", []):
            h = {k.lower(): v for k, v in (pg.get("headers") or {}).items()}
            if not h or (pg.get("status") or 0) >= 400:
                continue
            csp = h.get("content-security-policy", "")
            checks = {"content-security-policy": bool(csp), "x-content-type-options": "nosniff" in h.get("x-content-type-options", "").lower(),
                      "frame-protection": bool(h.get("x-frame-options")) or "frame-ancestors" in csp}
            if https:
                checks["strict-transport-security"] = bool(h.get("strict-transport-security"))
            for name, ok in checks.items():
                if not ok:
                    missing.setdefault(name, []).append(pg["route"])
        for name, pages in missing.items():
            out.append(_make(
                "SEC", f"header|{name}", f"Missing security header {name} on {pages[0]}{_more(pages)}",
                "security check", _steps(base_url, opts, login, pages[0]),
                [f"The page response has no {SEC_HEADERS[name]}."], f"Every page sends {SEC_HEADERS[name]}.", pages,
                "Request the page and expect the header in the response.", f"crawl-security:{pages[0]}"))
        bad: dict[str, set[str]] = {}
        for pg in result.get("pages", []):
            for c in pg.get("cookies") or []:
                sensitive = re.search(r"sess|sid|token|auth|jwt", c["name"], re.I)
                if sensitive and not c.get("httpOnly"):
                    bad.setdefault(c["name"], set()).add("not HttpOnly (JavaScript can read it)")
                if https and sensitive and not c.get("secure"):
                    bad.setdefault(c["name"], set()).add("not Secure (can be sent over http)")
                if c.get("sameSite") == "None" and not c.get("secure"):
                    bad.setdefault(c["name"], set()).add("SameSite=None without Secure")
        for name, problems in bad.items():
            out.append(_make(
                "SEC", f"cookie|{name}", f"Session cookie '{name}' is {sorted(problems)[0]}", "security check",
                _steps(base_url, opts, login, "/"), [f"Cookie `{name}`: {', '.join(sorted(problems))}."],
                "Session cookies are HttpOnly, Secure and have a SameSite value.", ["/"],
                "Open the page and inspect `context.cookies()` for the cookie's flags.", "crawl-security:/"))
    return out


def to_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    """All findings as reports, most serious kind first: security, errors, accessibility, layout, speed."""
    c = _checks(opts)
    reports: list[BugReport] = []
    if c["security"]:
        reports += security_reports(result, base_url, opts)
    if c["errors"]:
        reports += error_reports(result, base_url, opts)
    if c["a11y"]:
        reports += a11y_reports(result, base_url, opts)
    if c["layout"]:
        reports += layout_reports(result, base_url, opts)
    if c["perf"]:
        reports += perf_reports(result, base_url, opts)
    return reports[: int(opts.get("limit", 40))]


def crawl(project: Any, opts: dict[str, Any], graph: Any = None, sandbox: Any = None) -> list[BugReport]:
    base_url = opts.get("base_url")
    if not base_url:
        raise ValueError("crawl source needs base_url (a running local or staging instance)")
    base_url = str(base_url).rstrip("/")
    routes = opts.get("routes", "auto")
    if routes == "auto" or not routes:
        routes = auto_routes(graph) if graph is not None else ["/"]
    exclude = [w.lower() for w in RISKY + list(opts.get("exclude") or [])]
    login = opts.get("login")
    env: dict[str, str] = {}
    if login:
        for key, default in (("user_env", "QAP_CRAWL_USER"), ("password_env", "QAP_CRAWL_PASSWORD")):
            name = login.get(key, default)
            if not os.environ.get(name):
                raise ValueError(f"crawl login needs {name} in .env")
            env["QAP_CRAWL_USER" if key == "user_env" else "QAP_CRAWL_PASSWORD"] = os.environ[name]
    checks = _checks(opts)
    perf = {**DEFAULT_PERF, **(opts.get("perf") or {})}
    cfg = {"base_url": base_url, "map_localhost": _is_local(base_url), "routes": list(routes),
           "follow_links": bool(opts.get("follow_links", True)),
           "max_pages": int(opts.get("max_pages", 60)), "exclude": exclude,
           "timeout_ms": int(opts.get("timeout_s", 30)) * 1000, "settle_ms": int(opts.get("settle_s", 5)) * 1000,
           "checks": checks, "viewports": {**(opts.get("viewports") or DEFAULT_VIEWPORTS)},
           "perf": perf, "a11y_impacts": list(opts.get("a11y_impacts") or ["serious", "critical"]),
           "axe_path": AXE_PATH,
           "login": {k: v for k, v in (login or {}).items() if not k.endswith("_env")} | {"path": (login or {}).get("path", "/login")}
           if login else None}
    if "desktop" not in cfg["viewports"]:
        cfg["viewports"] = {"desktop": DEFAULT_VIEWPORTS["desktop"], **cfg["viewports"]}
    if sandbox is None:
        from qap.sandbox import DockerSandbox

        sandbox = DockerSandbox(opts.get("image", WEB_IMAGE))
    on = ", ".join(k for k, v in checks.items() if v)
    progress.doing(f"Crawling {base_url}: {len(routes)} known page(s), login {'on' if login else 'off'}, checks: {on}")
    with tempfile.TemporaryDirectory(prefix="qap-crawl-") as tmp:
        ws = Path(tmp)
        os.chmod(ws, 0o777)  # the container user writes the result file
        (ws / "crawl.js").write_text(CRAWL_JS)
        (ws / "crawl.json").write_text(json.dumps(cfg))
        res = sandbox.run("NODE_PATH=/opt/pw/node_modules node crawl.js", ws, env=env, network=True,
                          timeout_s=int(opts.get("total_timeout_s", 2400)))
        out_file = ws / "crawl-result.json"
        if not out_file.is_file():
            raise RuntimeError(f"crawler produced no result (exit {res.exit_code}): {res.output[-800:]}")
        result = json.loads(out_file.read_text())
    if result.get("fatal"):
        raise RuntimeError("crawler crashed: " + result["fatal"][:800])
    login_res = result.get("login")
    if login_res and not login_res.get("ok"):
        raise RuntimeError(f"crawl login failed: {login_res.get('error')}. Check the test account in .env "
                           "or set login.user_selector / password_selector / submit_selector.")
    if result.get("lighthouse_error"):
        progress.step(f"  ⚠ Lighthouse not available: {result['lighthouse_error']}"[:300])
    pages = result.get("pages", [])
    reports = to_reports(result, base_url, opts)
    if project is not None and "web" in (getattr(project, "plugins", None) or []):
        for r in reports:  # browser problems are reproduced with Playwright, not the unit-test plugin
            r.plugin = "web"
    kinds: dict[str, int] = {}
    for r in reports:
        kinds[r.id.split("-")[0]] = kinds.get(r.id.split("-")[0], 0) + 1
    progress.step(f"  Crawled {len(pages)} page(s) → {len(reports)} report(s)"
                  + (" (" + ", ".join(f"{k.lower()} {n}" for k, n in kinds.items()) + ")" if kinds else ""))
    result_summary = {"base_url": base_url, "login": login_res, "pages": pages,
                      "lighthouse": result.get("lighthouse"), "auth": result.get("auth")}
    crawl.last_result = result_summary  # type: ignore[attr-defined]
    return reports
