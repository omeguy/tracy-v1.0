# core/notification/email_notifier.py

import smtplib
from email.message import EmailMessage


class EmailNotifier:
    """
    SMTP email notifier.
    The caller supplies the subject for each email so strategy events stay explicit.
    """

    def __init__(
        self,
        smtp_host: str,
        smtp_port: int,
        username: str,
        password: str,
        from_address: str,
        to_addresses,
        security: str = "starttls",
        logger=None,
    ):
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.username = username
        self.password = password
        self.from_address = from_address
        self.to_addresses = to_addresses if isinstance(to_addresses, list) else [to_addresses]
        self.security = str(security or "starttls").strip().lower()
        self.logger = logger

    def send(self, message: str, subject: str = None) -> dict:
        """
        Send one email. Missing config or subject is logged and does not crash the bot.
        """
        if not subject:
            if self.logger:
                self.logger.error("[EmailNotifier] Missing email subject - email not sent.")
            return {"ok": False, "channel": "email", "error": "missing_subject"}

        missing = []
        if not self.smtp_host:
            missing.append("SMTP_HOST")
        if not self.smtp_port:
            missing.append("SMTP_PORT")
        if not self.username:
            missing.append("SMTP_USER")
        if not self.password:
            missing.append("SMTP_PASS")
        if not self.from_address:
            missing.append("EMAIL_FROM")
        if not self.to_addresses:
            missing.append("EMAIL_TO")
        if missing:
            if self.logger:
                self.logger.error(f"[EmailNotifier] Missing SMTP configuration: {', '.join(missing)}")
            return {
                "ok": False,
                "channel": "email",
                "error": "missing_smtp_config",
                "missing": missing,
            }

        try:
            msg = EmailMessage()
            msg["From"] = self.from_address
            msg["To"] = ", ".join(self.to_addresses)
            msg["Subject"] = str(subject)
            msg.set_content(str(message))

            if self.security == "ssl":
                server = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=10)
            else:
                server = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=10)

            with server:
                if self.security == "starttls":
                    server.starttls()
                elif self.security != "none":
                    raise ValueError("SMTP security must be one of: starttls, ssl, none")

                server.login(self.username, self.password)
                server.send_message(msg)

            if self.logger:
                self.logger.info("[EmailNotifier] Email sent successfully.")
            return {
                "ok": True,
                "channel": "email",
                "smtp_host": self.smtp_host,
                "smtp_port": self.smtp_port,
                "security": self.security,
                "to": self.to_addresses,
            }

        except Exception as e:
            if self.logger:
                self.logger.error(f"[EmailNotifier] Failed to send email: {e}")
            return {"ok": False, "channel": "email", "error": str(e)}
