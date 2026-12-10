"""Gate notifications. Batched: one message per gate per stage, never per item."""

from __future__ import annotations

import os
from typing import Protocol

from qap.config import ProjectConfig


class Notifier(Protocol):
    def gate_waiting(self, *, run_id: str, gate_id: str, summary: str, artifact_path: str) -> None: ...


class MultiNotifier:
    def __init__(self, notifiers: list[Notifier]):
        self.notifiers = notifiers

    def gate_waiting(self, **kw) -> None:
        for n in self.notifiers:
            try:
                n.gate_waiting(**kw)
            except Exception as e:  # a notification failure must not fail the run
                print(f"[qap] notification via {type(n).__name__} failed: {e}")


def build_notifier(project: ProjectConfig) -> MultiNotifier:
    from qap.notify.email import EmailNotifier
    from qap.notify.slack import SlackNotifier

    out: list[Notifier] = []
    hook_env = project.notify.slack_webhook_env
    if hook_env and os.environ.get(hook_env):
        out.append(SlackNotifier(os.environ[hook_env]))
    to_env = project.notify.email_to_env or "QAP_NOTIFY_EMAIL_TO"
    if os.environ.get("SMTP_HOST") and os.environ.get(to_env):
        out.append(EmailNotifier(os.environ[to_env]))
    return MultiNotifier(out)


def gate_message(run_id: str, gate_id: str, summary: str, artifact_path: str) -> str:
    return (f"QA pipeline run {run_id} is waiting at gate {gate_id}.\n{summary}\n"
            f"Artifact: {artifact_path}\n"
            f"Review: qap review {run_id} {gate_id} --approve | --reject"
            + (" | --edit" if gate_id != "G5" else "")
            + (f"\nOpen in the review UI: {os.environ['QAP_UI_URL'].rstrip('/')}/#/runs/{run_id}"
               if os.environ.get("QAP_UI_URL") else ""))
