# services/notification/hub.py

from typing import Dict, List, Optional

from config.loader import env, env_int, env_list
from .discordNotifier import DiscordNotifier
from .emailNotifier import EmailNotifier


class NotificationHub:
    """
    Crash-proof notification router.
    Config-driven, does NOT read env directly.
    """

    def __init__(self, logger):
        self.logger = logger
        self.channels = []
        self.channel_map = {}

    def add_channel(self, name: str, channel):
        key = name.lower().strip()
        self.channel_map[key] = channel
        self.channels.append(channel)

        if self.logger:
            self.logger.info(f"[NotificationHub] Registered channel: {key}")

    def send(self, message: str, channel: str = None, meta: dict = None):
        payload = self._format(message, meta)

        if channel:
            key = channel.lower()
            notifier = self.channel_map.get(key)

            if not notifier:
                self.logger.error(f"[NotificationHub] Unknown channel '{channel}'")
                return

            try:
                notifier.send(payload)
            except Exception as e:
                self.logger.error(f"[NotificationHub] Failed sending to '{key}': {e}")

            return

        # Broadcast
        for notifier in self.channels:
            try:
                notifier.send(payload)
            except Exception as e:
                name = notifier.__class__.__name__
                self.logger.error(f"[NotificationHub] Failed via {name}: {e}")

    def _format(self, message, meta):
        if not meta:
            return message

        parts = [message, "", "-----", ""]
        for k, v in meta.items():
            parts.append(f"{k}: {v}")
        return "\n".join(parts)

    # -----------------------------------------------------
    # Create hub from NotificationConfig
    # -----------------------------------------------------
    @classmethod
    def from_config(cls, notify_cfg, logger):
        hub = cls(logger)

        # Discord
        if notify_cfg.discord_webhook:
            from .discordNotifier import DiscordNotifier
            hub.add_channel("discord", DiscordNotifier(notify_cfg.discord_webhook, logger))

        # Email
        if (
            notify_cfg.email_host and notify_cfg.email_port and
            notify_cfg.email_user and notify_cfg.email_pass and
            notify_cfg.email_from and notify_cfg.email_to
        ):
            from .emailNotifier import EmailNotifier
            email_ch = EmailNotifier(
                smtp_host=notify_cfg.email_host,
                smtp_port=notify_cfg.email_port,
                username=notify_cfg.email_user,
                password=notify_cfg.email_pass,
                from_address=notify_cfg.email_from,
                to_addresses=notify_cfg.email_to,
                use_tls=True,
                logger=logger
            )
            hub.add_channel("email", email_ch)

        return hub

    def list_channels(self) -> list:
        """Return a list of registered channel names."""
        return list(self.channel_map.keys())
