from dataclasses import dataclass, field
from typing import Optional
from tracy.config.env_config import EnvConfig
from tracy.core.app_logger import AppLogger


@dataclass(slots=True)
class LoggerService:
    """
    Thin wrapper around AppLogger.
    Ensures all services use the same, correct logger name.
    """

    config: EnvConfig
    _logger: Optional[object] = field(init=False, default=None)

    def __post_init__(self):
        # Correct logger name: BOT_NAME, not APP_MODE
        logger_name = self.config.app.bot_name or "tracy"

        app_logger = AppLogger(logger_name=logger_name)
        self._logger = app_logger.get_logger()

    def get(self):
        return self._logger
