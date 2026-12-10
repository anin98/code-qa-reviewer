"""Local forge: pushes to a bare git repo on disk and records PRs as JSON files.

For e2e tests and dry runs where no hosted forge should be touched. PR records
are written next to the bare repo, in `<remote>.prs/<n>.json`.
"""

from __future__ import annotations

import json
from pathlib import Path

from qap.models import PullRequest


class LocalForge:
    name = "local"

    def __init__(self, remote: str | Path):
        self.remote = Path(remote)
        self.pr_dir = self.remote.with_name(self.remote.name + ".prs")

    def push_target(self) -> str:
        return str(self.remote)

    def _next_number(self) -> int:
        self.pr_dir.mkdir(parents=True, exist_ok=True)
        nums = [int(p.stem) for p in self.pr_dir.glob("*.json")]
        return max(nums, default=0) + 1

    def _save(self, pr: PullRequest, title: str = "", body: str = "") -> None:
        path = self.pr_dir / f"{pr.number}.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        data.update(pr.model_dump(mode="json"))
        if title:
            data["title"], data["body"] = title, body
        path.write_text(json.dumps(data, indent=2))

    def open_pr(self, *, bug_id, branch, base, title, body) -> PullRequest:
        n = self._next_number()
        pr = PullRequest(bug_id=bug_id, url=f"local://{self.remote.name}/pull/{n}", number=n, branch=branch, base=base)
        self._save(pr, title, body)
        return pr

    def close_pr(self, pr: PullRequest, comment: str) -> PullRequest:
        pr = pr.model_copy(update={"state": "closed"})
        self._save(pr)
        if comment:
            path = self.pr_dir / f"{pr.number}.json"
            data = json.loads(path.read_text())
            data.setdefault("comments", []).append(comment)
            path.write_text(json.dumps(data, indent=2))
        return pr

    def get_state(self, pr: PullRequest) -> str:
        path = self.pr_dir / f"{pr.number}.json"
        return json.loads(path.read_text())["state"] if path.exists() else "closed"

    def read(self, number: int) -> dict:
        return json.loads((self.pr_dir / f"{number}.json").read_text())
