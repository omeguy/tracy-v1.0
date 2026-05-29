# core/notification/discord_notifier.py

import requests


class DiscordNotifier:
    """Sends notifications to a Discord webhook safely."""

    def __init__(self, webhook_url, logger):
        self.webhook_url = webhook_url
        self.logger = logger

    def send(self, message: str) -> dict:
        """
        Send the message and return a structured delivery result.
        """
        if not self.webhook_url:
            self.logger.warning("[DiscordNotifier] No webhook URL configured - skipping send.")
            return {"ok": False, "channel": "discord", "error": "missing_webhook_url"}

        try:
            payload = {"content": message}
            resp = requests.post(self.webhook_url, json=payload, timeout=5)

            if resp.status_code not in (200, 204):
                error = f"Discord error {resp.status_code}: {resp.text}"
                self.logger.error(f"[DiscordNotifier] {error}")
                return {
                    "ok": False,
                    "channel": "discord",
                    "status_code": resp.status_code,
                    "error": error,
                }

            return {"ok": True, "channel": "discord", "status_code": resp.status_code}

        except Exception as e:
            self.logger.error(f"[DiscordNotifier] Exception while sending Discord message: {e}")
            return {"ok": False, "channel": "discord", "error": str(e)}
