
# bots/base/tracy.py

from core.botNode import BotNode, BotRunMode


class Tracy(BotNode):

    def __init__(self, *, loop_interval=1, enable_friday_preclose=False, **kwargs):
        super().__init__(**kwargs)

        # loop interval (how often strategy runs)
        self.loop_interval = int(loop_interval)

        # Friday pre-close permission switch (default False)
        self.enable_friday_preclose = bool(enable_friday_preclose)

        # Loud startup prints (AFTER overrides are applied)
        self.logger.info("------------------------------------------------------------------------------")
        self.logger.info(f"[{self.__class__.__name__}] BOT STARTUP")
        self.logger.info("------------------------------------------------------------------------------")
        self.logger.info(f"[{self.__class__.__name__}] loop_interval = {self.loop_interval}s")
        self.logger.info(f"[{self.__class__.__name__}] enable_friday_preclose = {self.enable_friday_preclose}")
        if self.enable_friday_preclose:
            self.logger.info(f"[{self.__class__.__name__}] Friday pre-close is ENABLED")
        else:
            self.logger.info(f"[{self.__class__.__name__}] Friday pre-close is DISABLED")
        self.logger.info("------------------------------------------------------------------------------")

    def step(self):
        # Extra safety: even if someone calls step() incorrectly, we don't trade unless TRADING
        if getattr(self, "mode", None) != BotRunMode.TRADING:
            return
        self.run_strategy()

    def run_strategy(self):
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement run_strategy()"
        )

    def stop_strategy(self):
        pass
