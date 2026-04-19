from dataclasses import dataclass, field
from typing import List, Optional
import MetaTrader5 as mt5

from .loader import env, env_int, env_float, env_list


# ============================================================
# APP CONFIG
# ============================================================
@dataclass(frozen=True, slots=True)
class AppConfig:
    mode: str              # dev | trade
    log_level: str         # DEBUG | INFO | ...
    bot_name: str          # bby, etc.

    @classmethod
    def load(cls) -> "AppConfig":
        mode = (env("APP_MODE") or "dev").lower()
        if mode not in ("dev", "trade"):
            raise ValueError("APP_MODE must be 'dev' or 'trade'")

        return cls(
            mode=mode,
            log_level=(env("LOG_LEVEL") or "INFO").upper(),
            bot_name=env("BOT_NAME") or "TracyBot",
        )


# ============================================================
# DATABASE CONFIG
# ============================================================
@dataclass(frozen=True, slots=True)
class DBConfig:
    host: str
    port: int
    user: str
    password: str
    name: str
    pool_name: str
    pool_size: int
    connect_timeout: int

    @classmethod
    def load(cls) -> "DBConfig":
        return cls(
            host=env("DB_HOST") or "localhost",
            port=env_int("DB_PORT") or 3306,
            user=env("DB_USER") or "root",
            password=env("DB_PASS") or "",
            name=env("DB_NAME") or "tracy_bot",
            pool_name=env("DB_POOL_NAME") or "tracy_pool",
            pool_size=env_int("DB_POOL_SIZE") or 10,
            connect_timeout=env_int("DB_CONNECT_TIMEOUT") or 8,
        )


# ============================================================
# REDIS CONFIG (same style: uses env helpers)
# ============================================================
@dataclass(frozen=True, slots=True)
class RedisConfig:
    host: str
    port: int
    db: int
    password: str

    prefix: str         # project namespace (tracy)
    bot_name: str       # instance name (bby)
    app_mode: str       # dev | trade

    pos_ttl: int
    hb_ttl: int
    lock_ttl: int

    max_connections: int

    @property
    def namespace(self) -> str:
        """
        Namespace for all keys in Redis.
        Example:
          prefix=tracy, app_mode=dev -> tracy:dev
          prefix=tracy, app_mode=trade -> tracy:trade
        """
        p = (self.prefix or "tracy").strip()
        m = (self.app_mode or "").strip()
        return f"{p}:{m}" if m else p

    def build_key(self, *parts: str) -> str:
        """
        Key format:
          <prefix>:<mode>:<bot_name>:<parts...>
        Example:
          tracy:dev:bby:hb
          tracy:dev:bby:pos:123
        """
        clean_parts = [str(p).strip() for p in parts if p is not None and str(p).strip()]
        return ":".join([self.namespace, self.bot_name, *clean_parts])

    @classmethod
    def load(cls) -> "RedisConfig":
        bot_name = env("BOT_NAME")
        if not bot_name:
            raise ValueError("BOT_NAME is missing in environment variables")

        # IMPORTANT: Redis app_mode should match APP_MODE used by the app config
        app_mode = (env("APP_MODE") or "dev").lower()
        if app_mode not in ("dev", "trade"):
            raise ValueError("APP_MODE must be 'dev' or 'trade'")

        return cls(
            host=env("REDIS_HOST") or "localhost",
            port=env_int("REDIS_PORT") or 6379,
            db=env_int("REDIS_DB") or 0,
            password=env("REDIS_PASSWORD") or "",

            prefix=env("REDIS_PREFIX") or "tracy",
            bot_name=bot_name,
            app_mode=app_mode,

            pos_ttl=env_int("REDIS_POS_TTL") or 0,
            hb_ttl=env_int("REDIS_HB_TTL") or 60,
            lock_ttl=env_int("REDIS_LOCK_TTL") or 15,

            max_connections=env_int("REDIS_MAX_CONNECTIONS") or 30,
        )


# ============================================================
# MT5 CONFIG
# ============================================================
TIMEFRAME_MAP = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
}


def parse_timeframe(raw: Optional[str]) -> Optional[int]:
    if not raw:
        return None

    raw = raw.strip().upper()

    if raw.startswith("TIMEFRAME_"):
        key = raw.replace("TIMEFRAME_", "")
        return TIMEFRAME_MAP.get(key)

    if raw in TIMEFRAME_MAP:
        return TIMEFRAME_MAP[raw]

    if raw.isdigit():
        numeric_tf = {
            1: mt5.TIMEFRAME_M1,
            5: mt5.TIMEFRAME_M5,
            15: mt5.TIMEFRAME_M15,
            30: mt5.TIMEFRAME_M30,
            60: mt5.TIMEFRAME_H1,
            240: mt5.TIMEFRAME_H4,
            1440: mt5.TIMEFRAME_D1,
        }
        return numeric_tf.get(int(raw))

    raise ValueError(f"Invalid timeframe: {raw}")


@dataclass(frozen=True, slots=True)
class MT5Config:
    login: int
    password: str
    server: str
    timeframe: Optional[int]

    @classmethod
    def load(cls) -> "MT5Config":
        raw_tf = env("MT5_TIMEFRAME") or env("TIMEFRAME")
        login = env_int("MT5_LOGIN")
        if login is None:
            raise ValueError("MT5_LOGIN is required")

        return cls(
            login=login,
            password=env("MT5_PASSWORD") or "",
            server=env("MT5_SERVER") or "",
            timeframe=parse_timeframe(raw_tf),
        )


# ============================================================
# TRADING CONFIG
# ============================================================
@dataclass(frozen=True, slots=True)
class TradingConfig:
    lot: float
    deviation: int
    magic: int              # ✅ NEW
    pip_range: int
    tp_pips: Optional[int]
    markets: List[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> "TradingConfig":

        return cls(
            lot=env_float("LOT") or 0.01,
            deviation=env_int("DEVIATION") or 10,
            magic=env_int("MAGIC") or 0,          # ✅ NEW
            pip_range=env_int("PIP_RANGE") or 10,
            tp_pips=env_int("TP_PIPS"),
            markets=env_list("MARKETS"),
        )



# ============================================================
# NOTIFICATION CONFIG
# ============================================================
@dataclass(frozen=True, slots=True)
class NotificationConfig:
    channel: str
    discord_webhook: Optional[str]
    email_host: Optional[str]
    email_port: Optional[int]
    email_user: Optional[str]
    email_pass: Optional[str]
    email_from: Optional[str]
    email_to: List[str]

    @classmethod
    def load(cls) -> "NotificationConfig":
        ch = env("NOTIFY_CHANNEL")
        if not ch:
            raise ValueError("NOTIFY_CHANNEL is required (e.g. discord or email)")

        return cls(
            channel=str(ch).strip().lower(),
            discord_webhook=env("DISCORD_WEBHOOK_URL"),

            # supports both naming styles
            email_host=env("SMTP_HOST") or env("EMAIL_SMTP_HOST"),
            email_port=env_int("SMTP_PORT") or env_int("EMAIL_SMTP_PORT"),
            email_user=env("SMTP_USER") or env("EMAIL_SMTP_USER"),
            email_pass=env("SMTP_PASS") or env("EMAIL_SMTP_PASSWORD"),

            email_from=env("EMAIL_FROM"),
            email_to=env_list("EMAIL_TO"),
        )



# ============================================================
# BOTMAP CONFIG
# ============================================================
@dataclass(slots=True)
class BotNodeMapEntry:
    class_name: str
    market: str
    symbols: List[str] = field(default_factory=list)
    instance_id: Optional[str] = None



@dataclass(slots=True)
class BotNodeMap:
    entries: List[BotNodeMapEntry] = field(default_factory=list)

    @classmethod
    def load(cls) -> "BotNodeMap":
        raw = env("BOT_NODE_MAP")
        if not raw:
            return cls()

        entries: List[BotNodeMapEntry] = []
        for chunk in raw.split(";"):
            part = chunk.strip()
            if not part:
                continue

            items = part.split(":")
            if len(items) != 3:
                raise ValueError(f"Invalid BOT_NODE_MAP segment: {chunk}")

            class_name = items[0].strip()
            market = items[1].strip()
            symbols = [s.strip() for s in items[2].split(",") if s.strip()]

            entries.append(BotNodeMapEntry(class_name, market, symbols))

        return cls(entries)
