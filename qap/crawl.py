"""`crawl` bug source: open every page of a running web app in a real browser and turn
runtime errors into bug reports for the right lane. Works for any web app.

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
        limit: 30                            # max reports

The browser runs in the qap-sandbox-web image (Playwright). `localhost` in base_url is
rewritten to the Docker host. Only GET page loads happen: nothing is clicked.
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
const { chromium } = require('@playwright/test');
const cfg = JSON.parse(fs.readFileSync('crawl.json', 'utf8'));
const out = { login: null, pages: [] };
const save = () => fs.writeFileSync('crawl-result.json', JSON.stringify(out, null, 1));
const origin = new URL(cfg.base_url).origin;
const risky = p => cfg.exclude.some(w => p.toLowerCase().includes(w));

async function firstVisible(page, sels) {
  for (const s of sels) {
    const loc = page.locator(s).first();
    try { if (await loc.isVisible({ timeout: 500 })) return loc; } catch (e) {}
  }
  return null;
}

(async () => {
  const browser = await chromium.launch({ args: ['--disable-dev-shm-usage'] });
  const context = await browser.newContext({ ignoreHTTPSErrors: true });
  const page = await context.newPage();
  let errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push({ kind: 'console', message: m.text(),
    url: (m.location() || {}).url || '' }); });
  page.on('pageerror', e => errors.push({ kind: 'exception', message: String(e.message || e), stack: String(e.stack || '') }));
  page.on('requestfailed', r => errors.push({ kind: 'request_failed', message: `${r.method()} ${r.url()} failed: ${(r.failure() || {}).errorText || ''}`, url: r.url() }));
  page.on('response', r => { if (r.status() >= 500) errors.push({ kind: 'http_5xx', message: `${r.request().method()} ${r.url()} returned ${r.status()}`, url: r.url() }); });

  if (cfg.login) {
    const L = cfg.login;
    try {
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
      out.login = { ok: true, landed: page.url() };
    } catch (e) {
      out.login = { ok: false, error: String(e.message || e).split('\n')[0] };
    }
    errors = [];
  }

  const queue = [...cfg.routes];
  const seen = new Set();
  while (queue.length && out.pages.length < cfg.max_pages) {
    const route = queue.shift();
    if (seen.has(route) || risky(route)) continue;
    seen.add(route);
    errors = [];
    let status = null, final = null, nav_error = null;
    try {
      const resp = await page.goto(origin + route, { waitUntil: 'load', timeout: cfg.timeout_ms });
      status = resp ? resp.status() : null;
      try { await page.waitForLoadState('networkidle', { timeout: cfg.settle_ms }); } catch (e) {}
      await page.waitForTimeout(800);
      final = new URL(page.url()).pathname;
      if (cfg.follow_links) {
        const links = await page.$$eval('a[href]', as => as.map(a => a.href));
        for (const h of links) {
          try { const u = new URL(h); if (u.origin === origin && !u.hash) {
            const p = u.pathname.replace(/\/$/, '') || '/'; if (!seen.has(p) && !queue.includes(p)) queue.push(p); } } catch (e) {}
        }
      }
    } catch (e) { nav_error = String(e.message || e).split('\n')[0]; }
    out.pages.push({ route, status, final, nav_error, errors });
    save();
  }
  await browser.close();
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


def to_reports(result: dict[str, Any], base_url: str, opts: dict[str, Any]) -> list[BugReport]:
    ignore = NOISE + list(opts.get("ignore") or [])
    host = urlparse(docker_url(base_url)).netloc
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
                    and urlparse(e.get("url", "")).netloc not in ("", host):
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
        rid = "CRAWL-" + hashlib.sha1(f"{kind}|{norm}".encode()).hexdigest()[:8]
        first = g["routes"][0]
        more = f" (+{len(g['routes']) - 1} more pages)" if len(g["routes"]) > 1 else ""
        title = f"{KIND_LABEL.get(kind, kind)} on {first}{more}: {g['message'][:100]}"
        steps = [f"1. Start the app at {base_url}."]
        if login:
            steps.append(f"2. Log in at {opts.get('login', {}).get('path', '/login')} with a test account.")
        steps.append(f"{len(steps) + 1}. Open {first} in a browser and wait for the page to finish loading.")
        body = "\n".join([
            "Found automatically by qap's page crawler (a real browser, no clicks).", "",
            "## Steps to reproduce", *steps, "",
            "## Actual", f"{KIND_LABEL.get(kind, kind)}:", "```", g["message"][:2000], "```",
            *(["Stack:", "```", g["stack"][:3000], "```"] if g["stack"] else []), "",
            "## Expected", "The page loads without errors.", "",
            f"## Pages affected ({len(g['routes'])})", *[f"- {r}" for r in g["routes"][:30]],
        ])
        reports.append(BugReport(id=rid, title=title[:200], body=body, source=f"crawl:{first}"))
    return reports[: int(opts.get("limit", 30))]


def crawl(project: Any, opts: dict[str, Any], graph: Any = None, sandbox: Any = None) -> list[BugReport]:
    base_url = opts.get("base_url")
    if not base_url:
        raise ValueError("crawl source needs base_url (a running local or staging instance)")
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
    cfg = {"base_url": docker_url(base_url), "routes": list(routes), "follow_links": bool(opts.get("follow_links", True)),
           "max_pages": int(opts.get("max_pages", 60)), "exclude": exclude,
           "timeout_ms": int(opts.get("timeout_s", 30)) * 1000, "settle_ms": int(opts.get("settle_s", 5)) * 1000,
           "login": {k: v for k, v in (login or {}).items() if not k.endswith("_env")} | {"path": (login or {}).get("path", "/login")}
           if login else None}
    if sandbox is None:
        from qap.sandbox import DockerSandbox

        sandbox = DockerSandbox(opts.get("image", WEB_IMAGE))
    progress.doing(f"Crawling {base_url}: {len(routes)} known page(s), login {'on' if login else 'off'}")
    with tempfile.TemporaryDirectory(prefix="qap-crawl-") as tmp:
        ws = Path(tmp)
        os.chmod(ws, 0o777)  # the container user writes the result file
        (ws / "crawl.js").write_text(CRAWL_JS)
        (ws / "crawl.json").write_text(json.dumps(cfg))
        res = sandbox.run("NODE_PATH=/opt/pw/node_modules node crawl.js", ws, env=env, network=True,
                          timeout_s=int(opts.get("total_timeout_s", 1800)))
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
    pages = result.get("pages", [])
    reports = to_reports(result, base_url, opts)
    progress.step(f"  Crawled {len(pages)} page(s): {sum(len(p.get('errors') or []) for p in pages)} error(s) → "
                  f"{len(reports)} report(s)")
    result_summary = {"base_url": base_url, "login": login_res, "pages": pages}
    crawl.last_result = result_summary  # type: ignore[attr-defined]
    return reports
