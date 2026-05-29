import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None

from .loader import env, env_int, env_list


def env_json_dict(key: str) -> Dict[str, Any]:
    """
    Read a JSON object from env for dynamic strategy parameters.
    Example: BOT_PARAMS_JSON={"lot":0.01,"deviation":10,"magic":10000,"timeframe":"M15","max_spread_points":0}
    """
    raw = env(key)
    if not raw:
        return {}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"{key} must be valid JSON: {e}") from e

    if not isinstance(data, dict):
        raise ValueError(f"{key} must be a JSON object")

    return data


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
    "M1": getattr(mt5, "TIMEFRAME_M1", 1),
    "M5": getattr(mt5, "TIMEFRAME_M5", 5),
    "M15": getattr(mt5, "TIMEFRAME_M15", 15),
    "M30": getattr(mt5, "TIMEFRAME_M30", 30),
    "H1": getattr(mt5, "TIMEFRAME_H1", 60),
    "H4": getattr(mt5, "TIMEFRAME_H4", 240),
    "D1": getattr(mt5, "TIMEFRAME_D1", 1440),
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
            1: TIMEFRAME_MAP["M1"],
            5: TIMEFRAME_MAP["M5"],
            15: TIMEFRAME_MAP["M15"],
            30: TIMEFRAME_MAP["M30"],
            60: TIMEFRAME_MAP["H1"],
            240: TIMEFRAME_MAP["H4"],
            1440: TIMEFRAME_MAP["D1"],
        }
        return numeric_tf.get(int(raw))

    raise ValueError(f"Invalid timeframe: {raw}")


@dataclass(frozen=True, slots=True)
class MT5Config:
    login: int
    password: str
    server: str

    @classmethod
    def load(cls) -> "MT5Config":
        login = env_int("MT5_LOGIN")
        if login is None:
            raise ValueError("MT5_LOGIN is required")

        return cls(
            login=login,
            password=env("MT5_PASSWORD") or "",
            server=env("MT5_SERVER") or "",
        )


# ============================================================
# TRADING CONFIG
# ============================================================
@dataclass(frozen=True, slots=True)
class TradingConfig:
    markets: List[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> "TradingConfig":
        return cls(
            markets=env_list("MARKETS"),
        )


@dataclass(frozen=True, slots=True)
class BotParamsConfig:
    """
    Dynamic bot parameters passed to strategies as self.bot_params.
    Keep bot-specific knobs here instead of scattering them across core config.
    Required shared keys:
      - lot: trade volume used by strategies
      - deviation: MT5 order deviation
      - magic: engine base magic used for dynamic per-bot magic allocation
      - timeframe: candle timeframe used by strategies (example: M15)
    """
    values: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "BotParamsConfig":
        values = env_json_dict("BOT_PARAMS_JSON")

        missing = [key for key in ("lot", "deviation", "magic", "timeframe") if key not in values]
        if missing:
            raise ValueError(f"BOT_PARAMS_JSON missing required key(s): {', '.join(missing)}")

        try:
            values["lot"] = float(values["lot"])
            values["deviation"] = int(values["deviation"])
            values["magic"] = int(values["magic"])
        except (TypeError, ValueError) as e:
            raise ValueError("BOT_PARAMS_JSON keys lot, deviation, and magic must be numeric") from e

        timeframe = parse_timeframe(str(values["timeframe"]))
        if timeframe is None:
            raise ValueError("BOT_PARAMS_JSON timeframe must be a valid MT5 timeframe")
        values["timeframe"] = int(timeframe)

        if values["lot"] <= 0:
            raise ValueError("BOT_PARAMS_JSON lot must be greater than 0")
        if values["deviation"] < 0:
            raise ValueError("BOT_PARAMS_JSON deviation must be 0 or greater")
        if values["magic"] <= 0:
            raise ValueError("BOT_PARAMS_JSON magic must be greater than 0")

        return cls(values=values)



# ============================================================
# NOTIFICATION CONFIG
# ============================================================
@dataclass(frozen=True, slots=True)
class NotificationConfig:
    channel: str
    discord_webhook: Optional[str]
    email_host: Optional[str]
    email_port: Optional[int]
    email_security: str
    email_user: Optional[str]
    email_pass: Optional[str]
    email_from: Optional[str]
    email_to: List[str]

    @classmethod
    def load(cls) -> "NotificationConfig":
        ch = env("NOTIFY_CHANNEL")
        if not ch:
            raise ValueError("NOTIFY_CHANNEL is required (e.g. discord or email)")
        channels = [x.strip().lower() for x in str(ch).split(",") if x.strip()]
        if not channels:
            raise ValueError("NOTIFY_CHANNEL is required (e.g. discord or email)")
        unknown = [x for x in channels if x not in ("discord", "email")]
        if unknown:
            raise ValueError(f"NOTIFY_CHANNEL contains unknown channel(s): {', '.join(unknown)}")
        channel = ",".join(channels)
        email_security = (env("SMTP_SECURITY") or env("EMAIL_SMTP_SECURITY") or "starttls").strip().lower()
        if email_security not in ("starttls", "ssl", "none"):
            raise ValueError("SMTP_SECURITY must be one of: starttls, ssl, none")

        email_host = env("SMTP_HOST") or env("EMAIL_SMTP_HOST")
        email_port = env_int("SMTP_PORT") or env_int("EMAIL_SMTP_PORT")
        email_user = env("SMTP_USER") or env("EMAIL_SMTP_USER")
        email_pass = env("SMTP_PASS") or env("EMAIL_SMTP_PASSWORD")
        email_from = env("EMAIL_FROM")
        email_to = env_list("EMAIL_TO")

        if "email" in channels:
            missing = []
            if not email_host:
                missing.append("SMTP_HOST")
            if not email_port:
                missing.append("SMTP_PORT")
            if not email_user:
                missing.append("SMTP_USER")
            if not email_pass:
                missing.append("SMTP_PASS")
            if not email_from:
                missing.append("EMAIL_FROM")
            if not email_to:
                missing.append("EMAIL_TO")
            if missing:
                raise ValueError(f"Email notification config missing: {', '.join(missing)}")

        if "discord" in channels and not env("DISCORD_WEBHOOK_URL"):
            raise ValueError("Discord notification config missing: DISCORD_WEBHOOK_URL")

        return cls(
            channel=channel,
            discord_webhook=env("DISCORD_WEBHOOK_URL"),

            # supports both naming styles
            email_host=email_host,
            email_port=email_port,
            email_security=email_security,
            email_user=email_user,
            email_pass=email_pass,
            email_from=email_from,
            email_to=email_to,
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
