# core/notification/discord_notifier.py

import requests

class DiscordNotifier:
    """Sends notifications to a Discord webhook safely."""

    def __init__(self, webhook_url, logger):
        self.webhook_url = webhook_url
        self.logger = logger

    def send(self, message: str):
        """
        Sends the message. Never crashes.
        """
        if not self.webhook_url:
            self.logger.warning("[DiscordNotifier] No webhook URL configured — skipping send.")
            return

        try:
            payload = {"content": message}
            resp = requests.post(self.webhook_url, json=payload, timeout=5)

            if resp.status_code not in (200, 204):
                self.logger.error(
                    f"[DiscordNotifier] Discord error {resp.status_code}: {resp.text}"
                )

        except Exception as e:
            self.logger.error(f"[DiscordNotifier] Exception while sending Discord message: {e}")
