import logging
import sys
import os
from datetime import datetime


class AppLogger:
    """
    Tracy Logger
    ------------
    - Reads raw env vars only (APP_MODE, LOG_LEVEL, BOT_NAME).
    - Does NOT import config loader or EnvConfig to avoid circular dependencies.
    - Provides console + file logging depending on mode.
    """

    def __init__(self, logger_name: str = None):
        # -------------------------
        # ENV VALUES (raw env only)
        # -------------------------
        env_mode = (os.getenv("APP_MODE") or "").strip().lower()
        env_level = (os.getenv("LOG_LEVEL") or "").strip().upper()
        bot_name = (os.getenv("BOT_NAME") or "").strip()

        if not env_mode:
            raise RuntimeError("APP_MODE missing in environment")
        if env_mode not in ("dev", "trade"):
            raise RuntimeError("APP_MODE must be 'dev' or 'trade'")

        if not env_level:
            raise RuntimeError("LOG_LEVEL missing in environment")

        # Default logger name -> BOT_NAME.
        if logger_name is None:
            if not bot_name:
                raise RuntimeError(
                    "Logger name not provided AND BOT_NAME missing in environment"
                )
            logger_name = bot_name

        # -------------------------
        # Store mode + log level
        # -------------------------
        self.mode = env_mode

        # Convert LOG_LEVEL string to logging level safely
        level = getattr(logging, env_level, logging.INFO)

        # -------------------------
        # Logger instance
        # -------------------------
        self.logger = logging.getLogger(logger_name)
        self.logger.setLevel(level)
        self.logger.propagate = False

        # Remove old handlers to prevent duplicates
        if self.logger.handlers:
            for h in list(self.logger.handlers):
                self.logger.removeHandler(h)

        # -------------------------
        # Formatter
        # -------------------------
        if self.mode == "dev":
            formatter = logging.Formatter(
                "%(asctime)s | %(levelname)s | %(name)s | [%(filename)s:%(lineno)d] | %(message)s",
                "%Y-%m-%d %H:%M:%S",
            )
        else:
            formatter = logging.Formatter(
                "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                "%Y-%m-%d %H:%M:%S",
            )

        # -------------------------
        # Console Handler
        # -------------------------
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        self.logger.addHandler(console_handler)

        # -------------------------
        # File Handler (optional)
        # -------------------------
        file_logging = (os.getenv("LOG_TO_FILE") or "1").strip().lower()
        if file_logging in ("1", "true", "yes", "y", "on"):
            try:
                base_dir = "logs"
                log_dir = os.path.join(base_dir, self.mode)
                os.makedirs(log_dir, exist_ok=True)

                log_file = os.path.join(
                    log_dir,
                    f"{logger_name}_{datetime.now().strftime('%Y-%m-%d')}.log",
                )

                file_handler = logging.FileHandler(log_file, encoding="utf-8")
                file_handler.setLevel(level)
                file_handler.setFormatter(formatter)
                self.logger.addHandler(file_handler)

            except Exception as e:
                self.logger.warning(f"File logging unavailable: {e}")

        # -------------------------
        # In-memory API log capture
        # -------------------------
        for handler in logging.getLogger().handlers:
            if getattr(handler, "_tracy_capture_handler", False):
                self.logger.addHandler(handler)

        # -------------------------
        # Startup log
        # -------------------------
        self.logger.info(
            f"Logger initialized - mode={self.mode}, level={env_level}, logger_name={logger_name}"
        )

    def get_logger(self):
        return self.logger
