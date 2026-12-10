from __future__ import annotations

import httpx

from qap.notify.base import gate_message


class SlackNotifier:
    def __init__(self, webhook_url: str):
        self.url = webhook_url

    def gate_waiting(self, *, run_id, gate_id, summary, artifact_path) -> None:
        httpx.post(self.url, json={"text": gate_message(run_id, gate_id, summary, artifact_path)},
                   timeout=10).raise_for_status()
