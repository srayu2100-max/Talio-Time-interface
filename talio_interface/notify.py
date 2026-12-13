"""Alerts by email (SMTP) and LINE (Messaging API push message)."""
from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

import requests

log = logging.getLogger("talio.notify")


class Notifier:
    def __init__(self, cfg: dict, site_name: str = ""):
        self.cfg = cfg or {}
        self.site = site_name

    def wants(self, event: str) -> bool:
        """event: 'job_failed' | 'device_offline' | 'unmatched'"""
        return event in (self.cfg.get("on") or ["job_failed", "device_offline"])

    def send(self, event: str, text: str) -> list[str]:
        if not self.wants(event):
            return []
        title = f"Talio Time Interface{(' · ' + self.site) if self.site else ''}"
        errors = []
        for name, fn in (("email", self._email), ("line", self._line)):
            c = self.cfg.get(name) or {}
            if c.get("enabled"):
                try:
                    fn(c, title, text)
                except Exception as e:  # an alert failing must never stop syncing
                    errors.append(f"{name}: {e}")
                    log.warning("Alert by %s failed: %s", name, e)
        return errors

    @staticmethod
    def _email(c: dict, title: str, text: str):
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = c.get("from") or c.get("username")
        msg["To"] = ", ".join(c.get("to") or [])
        msg.set_content(text)
        port = int(c.get("smtp_port") or 587)
        if port == 465:
            server = smtplib.SMTP_SSL(c["smtp_host"], port, context=ssl.create_default_context(), timeout=20)
        else:
            server = smtplib.SMTP(c["smtp_host"], port, timeout=20)
            server.starttls(context=ssl.create_default_context())
        with server:
            if c.get("username"):
                server.login(c["username"], c.get("password") or "")
            server.send_message(msg)

    @staticmethod
    def _line(c: dict, title: str, text: str):
        r = requests.post("https://api.line.me/v2/bot/message/push", timeout=20,
                          headers={"Authorization": f"Bearer {c['channel_token']}"},
                          json={"to": c["to"], "messages": [{"type": "text", "text": f"{title}\n{text}"[:4900]}]})
        if r.status_code >= 300:
            raise RuntimeError(f"LINE returned {r.status_code}")
