"""Forge interface: where branches are pushed and pull requests opened."""

from __future__ import annotations

from typing import Protocol

from qap.models import PullRequest


class Forge(Protocol):
    name: str

    def push_target(self) -> str:
        """Remote URL/path that branches are pushed to (may embed a scoped token)."""
        ...

    def open_pr(self, *, bug_id: str, branch: str, base: str, title: str, body: str) -> PullRequest: ...

    def close_pr(self, pr: PullRequest, comment: str) -> PullRequest: ...

    def get_state(self, pr: PullRequest) -> str: ...
