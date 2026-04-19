# core/notification/email_notifier.py

import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart


class EmailNotifier:
    """
    A safe, production-ready email notifier.
    Uses SMTP and never crashes the system.
    """

    def __init__(
        self,
        smtp_host: str,
        smtp_port: int,
        username: str,
        password: str,
        from_address: str,
        to_addresses,
        use_tls: bool = True,
        logger=None
    ):
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.username = username
        self.password = password
        self.from_address = from_address
        self.to_addresses = (
            to_addresses if isinstance(to_addresses, list) else [to_addresses]
        )
        self.use_tls = use_tls
        self.logger = logger

    def send(self, message: str):
        """
        Sends email safely — errors are logged and never raised.
        """
        if not all([self.smtp_host, self.smtp_port, self.username, self.password]):
            if self.logger:
                self.logger.error("[EmailNotifier] Missing SMTP configuration — email not sent.")
            return

        try:
            # Construct email
            msg = MIMEMultipart()
            msg["From"] = self.from_address
            msg["To"] = ", ".join(self.to_addresses)
            msg["Subject"] = "Trading Bot Notification"
            msg.attach(MIMEText(message, "plain"))

            # Connect to SMTP server
            server = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=10)

            if self.use_tls:
                server.starttls()

            server.login(self.username, self.password)

            server.sendmail(self.from_address, self.to_addresses, msg.as_string())
            server.quit()

            if self.logger:
                self.logger.info("[EmailNotifier] Email sent successfully.")

        except Exception as e:
            if self.logger:
                self.logger.error(f"[EmailNotifier] Failed to send email: {e}")
