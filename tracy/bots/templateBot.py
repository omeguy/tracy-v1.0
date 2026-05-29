# bots/templateBot.py

from bots.base.tracy import Tracy


class TemplateBot(Tracy):
    """
    Starter template for uploaded strategies.

    Engine injects these dependencies through Tracy/BotNode:
      self.mt5          MT5 service wrapper
      self.config       full parsed EnvConfig
      self.bot_params   dynamic BOT_PARAMS_JSON dict
      self.notifier     NotificationHub
      self.db           DBManager
      self.logger       app logger
      self.market       market name from BOT_NODE_MAP
      self.symbol       symbol from BOT_NODE_MAP
      self.cache        Redis Cache wrapper
      self.magic        one engine-assigned base magic for this bot instance

    Important BotNode batteries:
      self.magic_for(slot)        derive owned leg magic from self.magic
      self.owned_magic_slots()    declare slots this strategy owns
      self.owned_magics()         actual magic numbers for cleanup/recovery
      self.set_mode(...)          runtime mode changes
      self.soft_stop(...)         stop loop without closing positions
      self.system_stop(...)       cancel/close owned exposure for crash/panic paths
      self.cache                  heartbeat, open-ticket sets, JSON helpers
      self.db                     position/order/event persistence helpers

    Magic slot rule:
      The engine assigns one base magic per bot. Do not add +1/+2 manually.
      Use slots instead:
        self.magic_for(0) -> base*100 + 0
        self.magic_for(1) -> base*100 + 1

      Example:
        self.magic = 361
        self.magic_for(0) == 36100
        self.magic_for(1) == 36101

      Another bot with self.magic = 362 gets 36200, 36201, ...
      That prevents overlap while the orchestrator still manages one magic per bot.
    """

    def __init__(self, **kwargs):
        """
        Runs once when Engine creates the bot.

        Change loop_interval to control how often step() runs.
        Keep enable_friday_preclose off unless this strategy uses pending orders
        that should be canceled near Friday close.
        """
        super().__init__(
            loop_interval=3,
            enable_friday_preclose=False,
            **kwargs,
        )

        # Read strategy parameters from BOT_PARAMS_JSON.
        # Required shared keys already validated by config:
        # lot, deviation, magic, timeframe.
        self.volume = float(self.bot_params["lot"])
        self.timeframe = int(self.bot_params["timeframe"])

        # Define strategy-owned magic numbers using slots.
        # Single-leg strategies can use only slot 0.
        self.magic_entry = self.magic_for(0)

        # Add more slots only when your strategy really has more independent legs.
        # self.magic_runner = self.magic_for(1)
        # self.magic_hedge = self.magic_for(2)

        self.logger.info(
            f"[{self.__class__.__name__}] ready "
            f"symbol={self.symbol} market={self.market} base_magic={self.magic} "
            f"entry_magic={self.magic_entry}"
        )

    def owned_magic_slots(self):
        """
        Tell BotNode which slot magics belong to this strategy.

        BotNode uses this for:
          - system_stop pending-order cancellation
          - system_stop owned-position closing
          - any future shared recovery/ownership checks

        If you add self.magic_for(1), self.magic_for(2), etc, add the slots here.
        """
        return [0]

    def step(self):
        """
        Main strategy logic.

        BotNode calls this only when the policy says mode == TRADING.
        Before step(), BotNode already handled:
          - Redis heartbeat/tick
          - position monitor/rebuild
          - warmup cycle
          - sleep/manage-only checks
          - Friday pre-close hook if enabled

        Keep this method focused on signal detection and trade actions.
        """
        # Example shape:
        # 1. read price/candles
        # 2. check risk/spread/session rules
        # 3. open using your magic slot, e.g. self.magic_entry
        # 4. store tickets/state if your strategy needs memory
        return

    def stop_strategy(self):
        """
        Optional cleanup hook.

        This runs after BotNode.system_stop() has already canceled/closed owned
        exposure during crash/panic cleanup. Do not close positions here.
        Use this for strategy-local state, logs, or final notifications.
        """
        self.logger.warning(f"[{self.__class__.__name__}] stop_strategy on {self.symbol}")
