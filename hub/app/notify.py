"""Instant error alerts (Slack incoming webhook + SMTP email) and the shared SMTP sender."""
from __future__ import annotations

import logging
import smtplib
import time
from collections import deque
from email.message import EmailMessage

log = logging.getLogger("hub.alerts")


def send_email(s, to: str, subject: str, body: str, headers: dict | None = None):
    if not s.smtp_host:
        raise RuntimeError("SMTP_HOST is not configured")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.mail_from, to, subject
    for k, v in (headers or {}).items():
        msg[k] = v
    msg.set_content(body)
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
        if s.smtp_starttls:
            smtp.starttls()
        if s.smtp_user:
            smtp.login(s.smtp_user, s.smtp_password)
        smtp.send_message(msg)


class Alerts:
    """Never raises. A per-key cooldown stops an outage from flooding Slack or your inbox."""

    def __init__(self, settings, http):
        self.s, self.http = settings, http
        self._last: dict[str, float] = {}
        self.history: deque = deque(maxlen=50)

    def send(self, title: str, message: str, level: str = "error", key: str | None = None) -> dict:
        now, key = time.time(), key or title
        if now - self._last.get(key, 0) < self.s.alert_cooldown:
            return {"throttled": True}
        self._last[key] = now
        channels = {}
        text = f"[{level.upper()}] {title}\n{message}"
        log.log(40 if level == "error" else 20, text)
        if self.s.slack_webhook_url:
            try:
                r = self.http.post(self.s.slack_webhook_url, json={"text": f"*[{level.upper()}] {title}*\n{message}"},
                                   timeout=10)
                channels["slack"] = r.status_code
            except Exception as exc:
                channels["slack"] = f"failed: {exc}"
        if self.s.smtp_host and self.s.alert_email_to:
            try:
                send_email(self.s, self.s.alert_email_to, f"[Hub {level}] {title}", message)
                channels["email"] = "sent"
            except Exception as exc:
                channels["email"] = f"failed: {exc}"
        self.history.append({"ts": now, "level": level, "title": title, "message": message, "channels": channels})
        return channels
