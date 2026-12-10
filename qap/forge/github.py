"""GitHub forge via the REST API. Needs GITHUB_TOKEN scoped to the target repo
(contents:write + pull_requests:write). Never merges."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import httpx

from qap.models import PullRequest

API = "https://api.github.com"


def repo_from_origin(repo_path: Path) -> str:
    url = subprocess.run(["git", "-C", str(repo_path), "remote", "get-url", "origin"],
                         capture_output=True, text=True).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    if not m:
        raise ValueError(f"cannot infer GitHub repo from origin {url!r}; set forge.repo in qap.yaml")
    return m.group(1)


class GitHubForge:
    name = "github"

    def __init__(self, repo: str, token: str):
        if not token:
            raise RuntimeError("GITHUB_TOKEN is required for the github forge")
        self.repo = repo
        self.token = token
        self.http = httpx.Client(base_url=API, timeout=30, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def push_target(self) -> str:
        return f"https://x-access-token:{self.token}@github.com/{self.repo}.git"

    def open_pr(self, *, bug_id, branch, base, title, body) -> PullRequest:
        r = self.http.post(f"/repos/{self.repo}/pulls",
                           json={"title": title, "head": branch, "base": base, "body": body, "draft": False})
        r.raise_for_status()
        d = r.json()
        return PullRequest(bug_id=bug_id, url=d["html_url"], number=d["number"], branch=branch, base=base)

    def close_pr(self, pr: PullRequest, comment: str) -> PullRequest:
        if comment:
            self.http.post(f"/repos/{self.repo}/issues/{pr.number}/comments", json={"body": comment}).raise_for_status()
        self.http.patch(f"/repos/{self.repo}/pulls/{pr.number}", json={"state": "closed"}).raise_for_status()
        return pr.model_copy(update={"state": "closed"})

    def get_state(self, pr: PullRequest) -> str:
        d = self.http.get(f"/repos/{self.repo}/pulls/{pr.number}").json()
        return "merged" if d.get("merged") else d.get("state", "open")
