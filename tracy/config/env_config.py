# config/env_config.py

from dataclasses import dataclass
from tracy.config.setup_config import (
    AppConfig,
    MT5Config,
    DBConfig,
    TradingConfig,
    BotParamsConfig,
    BotNodeMap,
    NotificationConfig,
    RedisConfig,
)


@dataclass(frozen=True, slots=True)
class EnvConfig:
    app: AppConfig
    mt5: MT5Config
    db: DBConfig
    trading: TradingConfig
    bot_params: BotParamsConfig
    botmap: BotNodeMap
    notify: NotificationConfig
    redis: RedisConfig

    @classmethod
    def load(cls, *, debug: bool = True):
        cfg = cls(
            app=AppConfig.load(),
            mt5=MT5Config.load(),
            db=DBConfig.load(),
            trading=TradingConfig.load(),
            bot_params=BotParamsConfig.load(),
            botmap=BotNodeMap.load(),
            notify=NotificationConfig.load(),
            redis=RedisConfig.load(),
        )

        # Only print debug if dev mode
        if debug and cfg.app.mode == "dev":
            cfg.debug_print()

        return cfg


    # ----------------------------------------
    # DEBUG PRINT - DEV MODE ONLY
    # ----------------------------------------
    def debug_print(self):
        print("\n================= ENV CONFIG LOADED =================")
        print(f"APP_MODE:          {self.app.mode}")
        print(f"LOG_LEVEL:         {self.app.log_level}")
        print(f"BOT_NAME:          {self.app.bot_name}")

        print(f"\nDB_HOST:          {self.db.host}")
        print(f"DB_PORT:           {self.db.port}")
        print(f"DB_USER:           {self.db.user}")
        print(f"DB_NAME:           {self.db.name}")

        print(f"\nREDIS_HOST:       {self.redis.host}")
        print(f"REDIS_PORT:        {self.redis.port}")
        print(f"REDIS_DB:          {self.redis.db}")
        print(f"REDIS_PREFIX:      {self.redis.prefix}")
        print(f"REDIS_NAMESPACE:   {self.redis.namespace}")
        print(f"REDIS_BOT_NAME:    {self.redis.bot_name}")
        print(f"REDIS_POS_TTL:     {self.redis.pos_ttl}")
        print(f"REDIS_HB_TTL:      {self.redis.hb_ttl}")
        print(f"REDIS_LOCK_TTL:    {self.redis.lock_ttl}")
        print(f"REDIS_MAX_CONNS:   {self.redis.max_connections}")


        

        print(f"\nMT5_LOGIN:        {self.mt5.login}")
        print(f"MT5_SERVER:        {self.mt5.server}")

        print(f"MARKETS:           {self.trading.markets}")
        print(f"BOT_LOT:           {self.bot_params.values.get('lot')}")
        print(f"BOT_MAGIC_BASE:    {self.bot_params.values.get('magic')}")
        print(f"BOT_DEVIATION:     {self.bot_params.values.get('deviation')}")
        print(f"BOT_TIMEFRAME:     {self.bot_params.values.get('timeframe')}")
        print(f"BOT_PARAMS_KEYS:   {sorted(self.bot_params.values.keys())}")

        print(f"\nBOT_NODE_MAP:      {len(self.botmap.entries)} entries")
        for entry in self.botmap.entries:
            print(f"  - {entry.class_name} | {entry.market} | {entry.symbols}")

        print(f"\nDISCORD_WEBHOOK:   {'set' if self.notify.discord_webhook else 'not set'}")
        print(f"SMTP_SECURITY:     {self.notify.email_security}")
        print(f"EMAIL_TO:          {self.notify.email_to}")
        print(f"NOTIFY_CHANNEL:    {self.notify.channel}")
        print("=====================================================\n")
