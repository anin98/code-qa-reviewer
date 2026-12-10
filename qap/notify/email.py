from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage

from qap.notify.base import gate_message


class EmailNotifier:
    def __init__(self, to: str):
        self.to = to

    def gate_waiting(self, *, run_id, gate_id, summary, artifact_path) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"[qap] {run_id}: gate {gate_id} waiting for review"
        msg["From"] = os.environ.get("QAP_NOTIFY_EMAIL_FROM", "qap@localhost")
        msg["To"] = self.to
        msg.set_content(gate_message(run_id, gate_id, summary, artifact_path))
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=15) as s:
            s.starttls()
            if os.environ.get("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
