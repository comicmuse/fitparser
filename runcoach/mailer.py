"""Outgoing email over SMTP.

Messages are sent on a background thread so that a slow or failing mail
server never delays a web request, and so that response times don't reveal
whether an email was actually sent (e.g. for password resets of accounts
that don't exist).
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import threading
from email.message import EmailMessage

from runcoach.config import SMTP_SECURITY_MODES, Config

log = logging.getLogger(__name__)

SMTP_TIMEOUT_S = 15


class Mailer:
    """Send plain-text email using the SMTP settings in ``Config``."""

    def __init__(self, config: Config):
        self._config = config

    @property
    def enabled(self) -> bool:
        return self._config.mail_enabled

    def send(self, to: str, subject: str, body: str) -> None:
        """Queue a message for sending. Never raises; failures are logged."""
        if not self.enabled:
            log.warning("Email not configured; dropping message %r", subject)
            return
        threading.Thread(
            target=self._send_now, args=(to, subject, body), daemon=True
        ).start()

    def _send_now(self, to: str, subject: str, body: str) -> None:
        cfg = self._config
        if cfg.smtp_security not in SMTP_SECURITY_MODES:
            # Config.from_env refuses these; never fall back to plaintext.
            log.error("Not sending email %r: unknown SMTP security %r",
                      subject, cfg.smtp_security)
            return
        msg = EmailMessage()
        msg["From"] = cfg.smtp_from
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        try:
            if cfg.smtp_security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    cfg.smtp_host, cfg.smtp_port, timeout=SMTP_TIMEOUT_S,
                    context=ssl.create_default_context(),
                )
            else:
                server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=SMTP_TIMEOUT_S)
            with server:
                if cfg.smtp_security == "starttls":
                    server.starttls(context=ssl.create_default_context())
                if cfg.smtp_username:
                    server.login(cfg.smtp_username, cfg.smtp_password)
                server.send_message(msg)
            log.info("Sent email %r", subject)
        except Exception:
            log.exception("Failed to send email %r", subject)
