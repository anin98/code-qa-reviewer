"""Right-lane inputs: bug reports from files, GitHub issues, the page crawler, the linter and the
security scanners (spec §7 `bug_sources`)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import httpx

from qap.config import ProjectConfig
from qap.models import BugReport


def _title_and_body(text: str, fallback: str) -> tuple[str, str]:
    m = re.match(r"\s*#\s+(.+)\n", text)
    if m:
        return m.group(1).strip(), text[m.end():].strip()
    first = text.strip().splitlines()[0] if text.strip() else fallback
    return first[:120], text.strip()


def from_files(project: ProjectConfig, pattern: str) -> list[BugReport]:
    out = []
    for p in sorted(project.repo_path.glob(pattern)):
        if p.is_file():
            title, body = _title_and_body(p.read_text(errors="replace"), p.stem)
            out.append(BugReport(id=p.stem, title=title, body=body,
                                 source=f"file:{p.relative_to(project.repo_path)}"))
    return out


def from_github(project: ProjectConfig, repo: str | None, labels: list[str], state: str = "open",
                limit: int = 50) -> list[BugReport]:
    from qap.forge.github import repo_from_origin

    repo = repo or project.forge.repo or repo_from_origin(project.repo_path)
    token = os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = httpx.get(f"https://api.github.com/repos/{repo}/issues", headers=headers, timeout=30,
                  params={"labels": ",".join(labels), "state": state, "per_page": min(limit, 100)})
    r.raise_for_status()
    return [BugReport(id=f"GH-{i['number']}", title=i["title"], body=i.get("body") or "",
                      source=f"github:{repo}#{i['number']}")
            for i in r.json() if "pull_request" not in i][:limit]


def load_reports(project: ProjectConfig, errors: list[str] | None = None, deps: Any = None,
                 run_id: str | None = None) -> list[BugReport]:
    """All reports from all sources. A failing source is recorded in `errors` (if given) and skipped.
    `crawl`, `lint` and `security` run in the sandbox, so they need `deps` (the run's dependencies)."""
    reports: list[BugReport] = []
    for src in project.bug_sources:
        kind = src.get("type")
        try:
            if kind == "file":
                reports += from_files(project, src["path"])
            elif kind in ("crawl", "lint", "security"):
                if deps is None:
                    raise ValueError(f"{kind} source needs a run context")
                if kind == "crawl":
                    from qap.crawl import crawl

                    reports += crawl(project, src, graph=deps.code_graph())
                elif kind == "security":
                    from qap.security import run_security

                    reports += run_security(deps, src, run_id)
                else:
                    from qap.lint import run_lint

                    reports += run_lint(deps, src, run_id)
            elif kind == "github_issues":
                reports += from_github(project, src.get("repo"), src.get("labels", ["bug"]),
                                       src.get("state", "open"), src.get("limit", 50))
            else:
                raise ValueError(f"unknown bug source type {kind!r}")
        except Exception as e:
            if errors is None:
                raise
            errors.append(f"{kind}: {type(e).__name__}: {e}"[:300])
    seen: set[str] = set()
    return [r for r in reports if not (r.id in seen or seen.add(r.id))]
