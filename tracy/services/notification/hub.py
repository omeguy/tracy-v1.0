# services/notification/hub.py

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

    def send(self, message: str, channel: str = None, meta: dict = None, subject: str = None):
        payload = self._format(message, meta)

        if channel:
            key = channel.lower()
            if "," in key:
                results = {}
                for one_channel in [x.strip() for x in key.split(",") if x.strip()]:
                    results[one_channel] = self.send(message, channel=one_channel, meta=meta, subject=subject)
                return {"ok": all(bool(v.get("ok")) for v in results.values()), "channels": results}

            notifier = self.channel_map.get(key)

            if not notifier:
                self.logger.error(f"[NotificationHub] Unknown channel '{channel}'")
                return {"ok": False, "channel": key, "error": "unknown_channel"}

            try:
                if key == "email":
                    return notifier.send(payload, subject=subject)
                else:
                    return notifier.send(payload)
            except Exception as e:
                self.logger.error(f"[NotificationHub] Failed sending to '{key}': {e}")
                return {"ok": False, "channel": key, "error": str(e)}

        # Broadcast
        results = {}
        if not self.channels:
            return {"ok": False, "error": "no_registered_channels", "channels": results}

        for notifier in self.channels:
            try:
                if notifier.__class__.__name__ == "EmailNotifier":
                    result = notifier.send(payload, subject=subject)
                else:
                    result = notifier.send(payload)
                results[result.get("channel") or notifier.__class__.__name__] = result
            except Exception as e:
                name = notifier.__class__.__name__
                self.logger.error(f"[NotificationHub] Failed via {name}: {e}")
                results[name] = {"ok": False, "channel": name, "error": str(e)}

        return {"ok": all(bool(v.get("ok")) for v in results.values()), "channels": results}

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
                security=notify_cfg.email_security,
                logger=logger
            )
            hub.add_channel("email", email_ch)

        return hub

    def list_channels(self) -> list:
        """Return a list of registered channel names."""
        return list(self.channel_map.keys())
