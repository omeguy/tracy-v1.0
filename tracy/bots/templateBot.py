# bots/dummy/templateBot.py

# ✅ Tracy is your base bot class (it already inherits BotNode behavior)
# Meaning:
# - it already has run() loop from BotNode
# - it already has cache/db/mt5/logger injected by Engine
# - it already supports modes (WARMUP/TRADING/SLEEP/MANAGE_ONLY)
from bots.base.tracy import Tracy


class TemplateBot(Tracy):
    """
    ✅ Minimal bot template (no strategy logic inside).

    This bot is meant to be a clean starting point for new bots.

    What you usually change:
      1) __init__ (optional):
         - tune how fast the bot loops (loop_interval)
         - enable/disable optional features like friday preclose
         - store your bot parameters (risk %, volume, etc)

      2) step():
         - this is where your trading logic goes
         - it is called ONLY when BotNode decides mode == TRADING

      3) stop_strategy() (optional):
         - runs AFTER system_stop has done safety cleanup
         - good for bot-specific cleanup/logs (NOT for closing positions)
    """

    def __init__(self, **kwargs):
        """
        ✅ Runs once when Engine creates the bot.

        Engine will call your bot like:
          bot = TemplateBot(mt5=..., config=..., magic=..., db=..., logger=..., market=..., symbol=..., cache=..., ...)

        Those values land inside **kwargs, and Tracy/BotNode stores them on self:
          self.mt5, self.config, self.db, self.logger, self.market, self.symbol, self.cache, etc
        """

        # ✅ Call parent constructor to correctly initialize the BotNode/Tracy internals
        # Important knobs here:
        # - loop_interval: seconds between cycles inside BotNode.run()
        # - enable_friday_preclose: if True, BotNode may run the Friday cancel-pending hook once/day
        super().__init__(
            loop_interval=3,              # bot loop runs every 3 seconds (after each cycle)
            enable_friday_preclose=False, # keep Friday pre-close feature off by default
            **kwargs,                     # engine-injected dependencies & config
        )

        # ✅ Use a single place for magic:
        # - Engine already passes a magic per bot (in your new engine)
        # - But we keep a safe fallback to config.trading.magic if needed
        #
        # NOTE: magic MUST be > 0 if you want system_stop to close/cancel ONLY this bot’s orders safely.
        self.magic = int(getattr(getattr(self.config, "trading", None), "magic", 0) or 0)

        # ✅ Log the bot identity so you can confirm Engine created it correctly
        self.logger.info(
            f"[{self.__class__.__name__}] Initialized "
            f"(market={self.market}, symbol={self.symbol}, bot={self.bot_name}, magic={self.magic})"
        )

    def step(self):
        """
        ✅ This method is called by BotNode.run() ONLY when mode == TRADING.

        BotNode.run() always does these BEFORE calling step():
          - sync mode from NodeEngine decision (policy output)
          - Redis tick / heartbeat (compulsory)
          - maintenance tick (position monitor + rebuild)
          - optional Friday pre-close hook
          - warmup/manage_only checks

        So step() should be ONLY your strategy/trading logic.
        """

        # Example: do nothing (safe template)
        # If you leave this empty, bot will run/heartbeat, but never trade.
        return

        # ✅ Example structure you’d later add:
        # tickets = self.cache.get_open_tickets(symbol=self.symbol, limit=100)
        # if not tickets:
        #     # open trade
        # else:
        #     # manage trade

    def stop_strategy(self):
        """
        ✅ Optional shutdown hook.

        This runs AFTER BotNode.system_stop() has already:
          1) stopped the bot loop
          2) canceled bot-owned pending orders (symbol+magic)
          3) closed bot-owned positions (symbol+magic)

        So DO NOT close positions here.
        Use this for:
          - saving bot state
          - custom logs
          - notifications
          - releasing extra resources
        """
        self.logger.warning(
            f"[{self.__class__.__name__}] stop_strategy() → stopping on {self.symbol}"
        )
