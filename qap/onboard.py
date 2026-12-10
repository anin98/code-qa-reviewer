"""`qap init <repo>`: look at a repo and write a qap.yaml that works without edits.

Everything is detected from the repo itself; nothing is specific to one project:
- plugins: node (package.json), python (pyproject/requirements/setup.py), plus web for a
  browser app (React/Vue/Svelte/Angular/Next/Vite...);
- base branch (origin's default, else the current branch), forge (GitHub from `origin`, else
  a local bare repo);
- the dev server's URL (port from vite/next config or the dev script) and the login page
  (from the code graph's routes);
- private npm scopes from .npmrc, the Python install command, the repo's own linter;
- bug sources: crawl (all checks) + security, lint when a linter is configured.
Then `checklist()` says what's still missing on this machine (env vars, Docker images).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WEB_DEPS = ("react", "vue", "svelte", "@angular/core", "next", "nuxt", "solid-js", "preact", "@sveltejs/kit",
            "@remix-run/react", "astro", "vite")
LOGIN_WORDS = ("login", "signin", "sign-in", "log-in", "auth/login")


@dataclass
class Detected:
    project: str
    base_branch: str = "main"
    plugins: list[str] = field(default_factory=list)
    web_app: bool = False
    base_url: str | None = None
    login_path: str | None = None
    npm_registries: dict[str, str] = field(default_factory=dict)
    python_install: str | None = None
    linter: str | None = None
    github_repo: str | None = None
    framework: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def env_prefix(self) -> str:
        return re.sub(r"[^A-Z0-9]+", "_", self.project.upper()).strip("_")


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        return ""


def _pkg(repo: Path) -> dict[str, Any]:
    try:
        return json.loads((repo / "package.json").read_text())
    except (OSError, ValueError):
        return {}


def _port(repo: Path, pkg: dict[str, Any], deps: dict[str, str]) -> int:
    dev = str((pkg.get("scripts") or {}).get("dev") or (pkg.get("scripts") or {}).get("start") or "")
    m = re.search(r"(?:--port[ =]|-p\s+)(\d{2,5})", dev)
    if m:
        return int(m.group(1))
    for name in ("vite.config.js", "vite.config.ts", "vite.config.mjs", "vite.config.mts"):
        f = repo / name
        if f.is_file():
            m = re.search(r"server\s*:\s*\{[^}]*?port\s*:\s*(\d{2,5})", f.read_text(errors="replace"), re.S)
            return int(m.group(1)) if m else 5173
    if "next" in deps or "react-scripts" in deps or "nuxt" in deps:
        return 3000
    if "@angular/core" in deps:
        return 4200
    if "@sveltejs/kit" in deps or "vite" in deps:
        return 5173
    return 3000


def _framework(deps: dict[str, str]) -> str:
    for k, name in (("next", "Next.js"), ("nuxt", "Nuxt"), ("@sveltejs/kit", "SvelteKit"), ("@angular/core", "Angular"),
                    ("@remix-run/react", "Remix"), ("astro", "Astro"), ("vue", "Vue"), ("svelte", "Svelte"),
                    ("react", "React"), ("vite", "Vite")):
        if k in deps:
            return name + (" + Vite" if k in ("react", "vue", "svelte") and "vite" in deps else "")
    return ""


def _python_install(repo: Path) -> str | None:
    py = repo / "pyproject.toml"
    if py.is_file():
        text = py.read_text(errors="replace")
        extras = re.search(r"\[project\.optional-dependencies\](.*?)(?:\n\[|\Z)", text, re.S)
        for extra in ("test", "tests", "dev"):
            if extras and re.search(rf"^\s*{extra}\s*=", extras.group(1), re.M):
                return f"pip install -e '.[{extra}]'"
        if "[project]" in text or "[tool.poetry]" in text:
            return "pip install -e ."
    reqs = [f for f in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt") if (repo / f).is_file()]
    if reqs:
        return " && ".join(f"pip install -r {f}" for f in reqs)
    if (repo / "setup.py").is_file():
        return "pip install -e ."
    return None


def detect(repo: Path) -> Detected:
    from qap.lint import detect as detect_linter

    repo = repo.resolve()
    d = Detected(project=repo.name)
    head = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    # origin's default branch, else the current one (symbolic-ref also works before the first commit)
    d.base_branch = head.split("/", 1)[1] if "/" in head else (_git(repo, "symbolic-ref", "--short", "HEAD") or "main")
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", _git(repo, "remote", "get-url", "origin"))
    d.github_repo = m.group(1) if m else None

    pkg = _pkg(repo)
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    has_node = bool(pkg)
    has_py = any((repo / f).is_file() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"))
    d.web_app = has_node and any(k in deps for k in WEB_DEPS)
    # The first plugin is primary (suite command, failure classification): a browser app's JS
    # comes first; otherwise a Python project file wins over a tooling-only package.json.
    if has_node and (d.web_app or not has_py):
        d.plugins.append("node")
    if has_py:
        d.plugins.append("python")
    if has_node and "node" not in d.plugins:
        d.plugins.append("node")
    if d.web_app:
        d.plugins.append("web")
        d.framework = _framework(deps)
        d.base_url = f"http://localhost:{_port(repo, pkg, deps)}"
    if not d.plugins:
        d.plugins = ["python"]
        d.notes.append("No package.json or Python project file found; assuming Python. Change `plugins:` if wrong.")

    npmrc = repo / ".npmrc"
    if npmrc.is_file():
        for line in npmrc.read_text(errors="replace").splitlines():
            m = re.match(r"\s*(@[\w.-]+):registry\s*=\s*(\S+)", line)
            if m:
                d.npm_registries[m.group(1)] = m.group(2)
    lock = repo / "package-lock.json"
    if lock.is_file():  # scoped packages resolved from a registry other than npmjs (e.g. GitHub Packages)
        text = lock.read_text(errors="replace")
        for m in re.finditer(r'"resolved"\s*:\s*"(https://[^"/]+)/(?:download/)?(@[\w.-]+)/', text):
            host, scope = m.groups()
            if "registry.npmjs.org" not in host and "registry.yarnpkg.com" not in host:
                d.npm_registries.setdefault(scope, host + "/")
    if "python" in d.plugins:
        d.python_install = _python_install(repo)
    found = detect_linter(repo)
    d.linter = found[0].split()[2] if found and found[0].startswith("npx") else (found[0].split()[0] if found else None)

    if d.web_app:
        try:
            from qap.codegraph import index_repo

            routes = [r.path for r in index_repo(repo).routes if r.kind == "page"]
        except Exception:
            routes = []
        login = [r for r in routes if any(w in r.lower() for w in LOGIN_WORDS) and "[" not in r and ":" not in r]
        d.login_path = sorted(login, key=len)[0] if login else None
    return d


def render_yaml(d: Detected) -> str:
    q = lambda s: json.dumps(s)  # safe YAML scalar
    lines = [f"# qap config for {d.project}. Written by `qap init`; edit freely.",
             f"project: {q(d.project)}", "repo_path: .", f"base_branch: {q(d.base_branch)}", "",
             f"plugins: [{', '.join(d.plugins)}]" + (f"          # {d.framework}" if d.framework else "")]
    if d.npm_registries:
        lines += ["", "node:", "  registries:", *[f"    {q(k)}: {v}" for k, v in d.npm_registries.items()],
                  "  token_env: QAP_NPM_TOKEN          # token in qap's .env, used only while installing"]
    if d.python_install:
        lines += ["", "python:", f"  install: {q(d.python_install)}"]
    login_block = []
    if d.login_path:
        login_block = ["    login:", f"      path: {d.login_path}",
                       f"      user_env: {d.env_prefix}_TEST_USER         # a test account, in qap's .env",
                       f"      password_env: {d.env_prefix}_TEST_PASSWORD"]
    if d.web_app:
        lines += ["", "web:", f"  base_url: {d.base_url}            # start the app first (e.g. npm run dev)",
                  *[ln[2:] for ln in login_block],
                  "  test_data_prefix: qap-test-         # anything click-through tests create is named qap-test-…"]
    lines += ["", "# Right lane: where bug reports come from.", "bug_sources:"]
    if d.web_app:
        lines += ["  # A real browser opens every page: errors, layout (desktop + mobile), accessibility,",
                  "  # speed (+ Lighthouse) and browser-side security.",
                  "  - type: crawl", f"    base_url: {d.base_url}", *login_block, "    limit: 40"]
    lines += ["  # Committed secrets (whole git history) and risky code. Runs offline.",
              "  - type: security", "    limit: 20"]
    if d.linter:
        lines += [f"  # The project's own linter ({d.linter}), errors only.", "  - type: lint", "    limit: 20"]
    lines += ["  # - type: github_issues                # needs GITHUB_TOKEN", "  #   labels: [bug]"]
    if shutil.which("uvx"):
        lines += ["", "serena: {enabled: true}               # better feature grouping (language servers)"]
    lines += ["", "executor: claude_code                 # writes fixes in Docker (stage 11)"]
    if d.github_repo:
        lines += ["forge:", "  type: github", f"  repo: {d.github_repo}"]
    else:
        lines += ["forge:                                # no GitHub remote: PRs go to a local bare repo",
                  "  type: local", f"  remote: ../qap-remotes/{d.project}.git"]
    lines += ["", "sandbox:", "  network: false                      # generated tests run offline", "  timeout_s: 900",
              "", "max_items:", "  reports: 20                         # raise once you trust the output", "",
              "gates:", "  auto_approve: {}", ""]
    return "\n".join(lines)


def checklist(d: Detected, env: dict[str, str] | None = None) -> list[tuple[bool, str]]:
    """(ok, line) items: what this machine still needs before `qap run` works for this repo."""
    env = dict(os.environ if env is None else env)
    items: list[tuple[bool, str]] = []
    items.append((bool(env.get("LLM_MODEL")), "LLM_MODEL (and LLM_BASE_URL / LLM_API_KEY) in qap's .env"))
    if d.login_path:
        for v in (f"{d.env_prefix}_TEST_USER", f"{d.env_prefix}_TEST_PASSWORD"):
            items.append((bool(env.get(v)), f"{v} in qap's .env (a test account for {d.login_path})"))
    if d.npm_registries:
        items.append((bool(env.get("QAP_NPM_TOKEN")), "QAP_NPM_TOKEN in qap's .env (reads the private npm packages)"))
    if d.github_repo:
        items.append((bool(env.get("GITHUB_TOKEN")), "GITHUB_TOKEN in qap's .env (only needed to open PRs at G5)"))
    items.append((bool(env.get("QAP_EXECUTOR_ANTHROPIC_API_KEY")),
                  "QAP_EXECUTOR_ANTHROPIC_API_KEY in qap's .env (only needed for the coding agent, stage 11)"))
    images = ["qap-sandbox:latest"] + (["qap-sandbox-web:latest"] if d.web_app else [])
    for img in images:
        ok = subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode == 0 \
            if shutil.which("docker") else False
        items.append((ok, f"Docker image {img}"))
    return items
