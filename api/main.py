# api/main.py
from __future__ import annotations
import time
import uuid
from typing import Any, Dict
import json
import os

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from api.deps import init_infra, close_infra, get_infra, ready_checks
from tracy.core.app_logger import AppLogger
from tracy.config.env_config import EnvConfig
from tracy.config.setup_config import NotificationConfig
from tracy.services.notification.hub import NotificationHub


class NotificationTestPayload(BaseModel):
    """
    Request body for sending a test notification through Tracy's configured channels.
    """

    message: str = Field(
        default="Tracy notification test",
        description="Message body to send. Metadata is appended below this text.",
    )
    subject: str | None = Field(
        default=None,
        description="Email subject. Required when sending to email. Discord ignores this field.",
    )
    channel: str | None = Field(
        default=None,
        description="Optional target channel. Use discord, email, or discord,email. If omitted, NOTIFY_CHANNEL from env is used.",
    )
    meta: Dict[str, Any] = Field(
        default_factory=dict,
        description="Optional key/value details appended under the message body.",
    )

    class Config:
        schema_extra = {
            "example": {
                "channel": "discord,email",
                "subject": "Tracy test notification",
                "message": "This is a test from the Tracy API.",
                "meta": {
                    "source": "api",
                    "purpose": "verify notification setup",
                },
            }
        }


def _env_bool(key: str, default: bool = True) -> bool:
    v = (os.getenv(key, "") or "").strip().lower()
    if not v:
        return bool(default)
    return v in ("1", "true", "yes", "y", "on")


def _require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = (os.getenv("TRACY_API_KEY", "") or "").strip()
    if not expected:
        return
    if x_api_key != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def _secret_state(value: Any) -> str:
    return "set" if str(value or "").strip() else "not set"


app = FastAPI(dependencies=[Depends(_require_api_key)])

ENGINE_COMMANDS = {"start", "stop", "panic"}
BOT_COMMANDS = {"bot_stop", "bot_resume", "bot_sleep", "bot_mode"}
BOT_MODES = {"manage_only", "trading", "sleep"}
STOP_WHO = {"user", "admin", "system"}


def _live_status(infra):
    redis_key = infra.cache.key("engine:status")
    data = infra.cache.get_json(redis_key)
    ttl = infra.cache.ttl(redis_key)
    return redis_key, data, ttl


def _live_bot_keys(infra) -> list[str]:
    _, data, _ = _live_status(infra)
    bots = (data or {}).get("bots") or []
    return [str(b.get("bot_key")) for b in bots if b.get("bot_key")]


def _live_bot(infra, bot_key: str) -> Dict[str, Any] | None:
    _, data, _ = _live_status(infra)
    bots = (data or {}).get("bots") or []
    for bot in bots:
        if str(bot.get("bot_key")) == str(bot_key):
            return bot
    return None


def _validate_engine_command(payload: Dict[str, Any], *, known_bot_keys: list[str] | None = None) -> Dict[str, Any]:
    """
    Normalize API payloads into the exact Redis command envelope the engine listener expects.
    This keeps bad commands out of Redis and makes API errors immediate.
    """
    cmd = str(payload.get("cmd", "")).strip().lower()
    if not cmd:
        raise HTTPException(status_code=400, detail="Missing 'cmd'")

    known_bot_keys = known_bot_keys or []

    if cmd in ENGINE_COMMANDS:
        if cmd == "start":
            return {"cmd": "start"}

        if cmd == "stop":
            who = str(payload.get("who") or "user").strip().lower()
            if who not in STOP_WHO:
                raise HTTPException(status_code=400, detail="who must be user, admin, or system")
            return {"cmd": "stop", "who": who}

        reason = str(payload.get("reason") or "manual panic").strip()
        return {"cmd": "panic", "reason": reason}

    if cmd not in BOT_COMMANDS:
        allowed = sorted(ENGINE_COMMANDS | BOT_COMMANDS)
        raise HTTPException(status_code=400, detail=f"Unsupported cmd '{cmd}'. Allowed: {allowed}")

    bot_key = str(payload.get("bot_key") or "").strip()
    if not bot_key:
        raise HTTPException(status_code=400, detail="bot_key is required for bot commands")

    if known_bot_keys and bot_key not in known_bot_keys:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"Unknown bot_key: {bot_key}",
                "known_bot_keys": known_bot_keys,
                "hint": "Use GET /bots or GET /engine/commands to see live bot keys.",
            },
        )

    if cmd == "bot_stop":
        who = str(payload.get("who") or "admin").strip().lower()
        if who not in STOP_WHO:
            raise HTTPException(status_code=400, detail="who must be user, admin, or system")
        return {"cmd": "bot_stop", "bot_key": bot_key, "who": who}

    if cmd == "bot_resume":
        return {"cmd": "bot_resume", "bot_key": bot_key}

    if cmd == "bot_sleep":
        seconds = int(payload.get("seconds") or 0)
        if seconds <= 0:
            raise HTTPException(status_code=400, detail="seconds must be greater than 0 for bot_sleep")
        return {"cmd": "bot_sleep", "bot_key": bot_key, "seconds": seconds}

    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in BOT_MODES:
        raise HTTPException(status_code=400, detail="mode must be manage_only, trading, or sleep")
    return {"cmd": "bot_mode", "bot_key": bot_key, "mode": mode}


@app.on_event("startup")
def startup():
    logger = AppLogger("Tracy.API").get_logger()

    infra = init_infra(logger=logger)

    try:
        ready_checks()
        logger.info("[API] READY (redis/db/tables/strategies ok)")
    except Exception as e:
        logger.error(f"[API] NOT READY {e}")
        raise

    # Auto-start engine after READY (first run only; no auto-restart on stop)
    # ENGINE_AUTOSTART=0 disables it
    if _env_bool("ENGINE_AUTOSTART", True):
        if infra.engine.is_running():
            logger.info("[API] Engine already running")
            return

        lock_name = f"api_autostart_engine:{infra.bot_name}"
        ttl = int(os.getenv("ENGINE_AUTOSTART_LOCK_TTL", "30") or "30")

        acquired = False
        token = None

        try:
            acquired, token = infra.cache.acquire_lock(lock_name, ttl=ttl)
        except Exception as e:
            logger.warning(f"[API] Autostart lock acquire failed: {e}")

        if acquired:
            try:
                res = infra.engine.start()
                if res.get("already_running"):
                    logger.info("[API] Engine already running")
                else:
                    logger.info("[API] Engine auto-started")
            except Exception as e:
                # Keep the API alive even if the engine cannot start.
                logger.error(f"[API] Engine auto-start FAILED {e}")
            finally:
                # best-effort release (only if Cache supports it)
                try:
                    if token:
                        infra.cache.release_lock(lock_name, token)
                except Exception:
                    pass
        else:
            logger.warning("[API] Autostart skipped (another API process is starting the engine).")


@app.on_event("shutdown")
def shutdown():
    close_infra()


@app.get("/")
def root():
    return {
        "ok": True,
        "service": "Tracy API",
        "ui": "/ui",
        "docs": "/docs",
        "health": {
            "ready": "GET /ready",
            "redis": "GET /health/redis",
            "db": "GET /health/db",
        },
        "engine": {
            "summary": "GET /engine",
            "status": "GET /engine/status",
            "live_status": "GET /engine/status/live",
            "commands": "GET /engine/commands",
            "start": "POST /engine/start",
            "stop": "POST /engine/stop",
            "restart": "POST /engine/restart",
            "logs": "GET /engine/logs",
        },
        "runtime": {
            "bots": "GET /bots",
            "bot_detail": "GET /bots/{bot_key}",
            "bot_command": "POST /bots/{bot_key}/cmd",
            "positions": "GET /positions",
            "positions_by_bot": "GET /positions/{bot_key}",
            "orders": "GET /orders",
            "orders_by_bot": "GET /orders/{bot_key}",
            "threads": "GET /threads",
        },
        "configuration": {
            "summary": "GET /config/summary",
            "notifications": "GET /notifications",
            "notification_test": "POST /notifications/test",
        },
    }


@app.get("/health/redis")
def health_redis():
    infra = get_infra()
    return {"ok": bool(infra.cache.ping())}


@app.get("/health/db")
def health_db():
    infra = get_infra()
    return {"ok": True, "result": infra.db.fetchone("SELECT 1")}


@app.get("/ready")
def ready():
    try:
        return ready_checks()
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get(
    "/config/summary",
    summary="Safe runtime config summary",
    description=(
        "Shows the parsed runtime config without exposing secrets. "
        "Passwords, webhooks, and API keys are reported only as set/not set."
    ),
)
def config_summary():
    """
    Safe config inspection for Docker/runtime debugging.
    This endpoint must never return raw secrets.
    """
    try:
        cfg = EnvConfig.load(debug=False)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Config invalid: {e}")

    notify_channels = [x.strip() for x in str(cfg.notify.channel).split(",") if x.strip()]

    return {
        "ok": True,
        "app": {
            "mode": cfg.app.mode,
            "bot_name": cfg.app.bot_name,
            "log_level": cfg.app.log_level,
            "api_key": _secret_state(os.getenv("TRACY_API_KEY")),
        },
        "bot_params": dict(cfg.bot_params.values),
        "trading": {
            "markets": cfg.trading.markets,
        },
        "notifications": {
            "channels": notify_channels,
            "discord_webhook": _secret_state(cfg.notify.discord_webhook),
            "smtp_host": cfg.notify.email_host,
            "smtp_port": cfg.notify.email_port,
            "smtp_security": cfg.notify.email_security,
            "smtp_user": _secret_state(cfg.notify.email_user),
            "smtp_pass": _secret_state(cfg.notify.email_pass),
            "email_from": cfg.notify.email_from,
            "email_to_count": len(cfg.notify.email_to or []),
        },
        "mt5": {
            "login": _secret_state(cfg.mt5.login),
            "server": cfg.mt5.server,
            "password": _secret_state(cfg.mt5.password),
        },
        "db": {
            "host": cfg.db.host,
            "port": cfg.db.port,
            "name": cfg.db.name,
            "user": cfg.db.user,
            "password": _secret_state(cfg.db.password),
            "pool_name": cfg.db.pool_name,
            "pool_size": cfg.db.pool_size,
            "connect_timeout": cfg.db.connect_timeout,
        },
        "redis": {
            "host": cfg.redis.host,
            "port": cfg.redis.port,
            "db": cfg.redis.db,
            "password": _secret_state(cfg.redis.password),
            "prefix": cfg.redis.prefix,
            "namespace": cfg.redis.namespace,
            "bot_name": cfg.redis.bot_name,
            "pos_ttl": cfg.redis.pos_ttl,
            "hb_ttl": cfg.redis.hb_ttl,
            "lock_ttl": cfg.redis.lock_ttl,
            "max_connections": cfg.redis.max_connections,
        },
        "botmap": [
            {
                "class_name": entry.class_name,
                "market": entry.market,
                "symbols": entry.symbols,
            }
            for entry in (cfg.botmap.entries or [])
        ],
    }


@app.get("/engine")
def engine_root():
    return {
        "ok": True,
        "control": {
            "status": "GET /engine/status",
            "live_status": "GET /engine/status/live",
            "start": "POST /engine/start",
            "stop": "POST /engine/stop",
            "restart": "POST /engine/restart",
            "command_helper": "GET /engine/commands",
            "queue_command": "POST /engine/cmd",
        },
        "observe": {
            "logs": "GET /engine/logs",
            "pretty_logs": "GET /engine/logs/pretty",
            "bots": "GET /bots",
            "threads": "GET /threads",
            "positions": "GET /positions",
            "orders": "GET /orders",
        },
    }


@app.get("/engine/status")
def engine_status():
    infra = get_infra()
    return infra.engine.status()


@app.get("/engine/status/live")
def engine_status_live():
    infra = get_infra()

    redis_key = infra.cache.key("engine:status")

    data = infra.cache.get_json(redis_key)
    ttl = infra.cache.ttl(redis_key)

    return {
        "ok": True,
        "source": "redis",
        "redis_key": redis_key,
        "found": data is not None,
        "ttl": ttl,  # -1 = no expiry, -2 = missing (redis convention)
        "engine_process_running": bool(infra.engine.is_running()),
        "data": data,
    }


@app.post("/engine/start")
def engine_start():
    infra = get_infra()
    return infra.engine.start()


@app.post("/engine/stop")
def engine_stop(timeout_sec: int = 12):
    infra = get_infra()
    timeout_sec = max(1, int(timeout_sec))
    return infra.engine.stop(timeout_sec=timeout_sec)


@app.post("/engine/restart")
def engine_restart(timeout_sec: int = 12):
    infra = get_infra()
    timeout_sec = max(1, int(timeout_sec))
    return infra.engine.restart(timeout_sec=timeout_sec)


@app.get("/engine/logs")
def engine_logs(tail: int = 200):
    infra = get_infra()
    tail = max(1, min(int(tail), 2000))
    return {"ok": True, "tail": tail, "items": infra.engine.logs(tail=tail)}


@app.get("/engine/logs/pretty", response_class=PlainTextResponse)
def engine_logs_pretty(tail: int = 200, with_ts: int = 1):
    infra = get_infra()
    tail = max(1, min(int(tail), 2000))

    items = infra.engine.logs(tail=tail)

    lines = []
    last_stream = None

    for it in items:
        ts = it.get("ts")
        stream = it.get("stream") or ""
        line = it.get("line") or ""

        if last_stream is not None and stream != last_stream:
            lines.append("")
        last_stream = stream

        if with_ts:
            lines.append(f"{ts:.3f} [{stream}] {line}")
        else:
            lines.append(f"[{stream}] {line}")

    return "\n".join(lines)


@app.get(
    "/engine/commands",
    summary="Engine command helper",
    description=(
        "Lists engine-level and bot-level Redis commands accepted by POST /engine/cmd. "
        "Use GET /bots or the live_bot_keys field here to copy the exact bot_key."
    ),
)
def engine_commands():
    infra = get_infra()
    redis_key, data, ttl = _live_status(infra)
    bots = (data or {}).get("bots") or []
    bot_keys = [str(b.get("bot_key")) for b in bots if b.get("bot_key")]
    example_bot_key = bot_keys[0] if bot_keys else "copy-from-GET-/bots"

    return {
        "ok": True,
        "queue_key": infra.cache.key("engine:cmd"),
        "live_status": {
            "redis_key": redis_key,
            "ttl": ttl,
            "engine_status_found": data is not None,
        },
        "live_bot_keys": bot_keys,
        "engine_commands": [
            {
                "purpose": "Start the current in-process engine object.",
                "body": {"cmd": "start"},
            },
            {
                "purpose": "Stop the current engine gracefully.",
                "body": {"cmd": "stop", "who": "user"},
                "fields": {"who": "user | admin | system"},
            },
            {
                "purpose": "Trigger full panic shutdown.",
                "body": {"cmd": "panic", "reason": "manual panic"},
            },
        ],
        "bot_commands": [
            {
                "purpose": "Stop one bot node through the engine controller.",
                "body": {"cmd": "bot_stop", "bot_key": example_bot_key, "who": "admin"},
                "fields": {"who": "user | admin | system"},
            },
            {
                "purpose": "Resume one stopped/sleeping bot node.",
                "body": {"cmd": "bot_resume", "bot_key": example_bot_key},
            },
            {
                "purpose": "Put one bot to sleep for a fixed number of seconds.",
                "body": {"cmd": "bot_sleep", "bot_key": example_bot_key, "seconds": 300},
            },
            {
                "purpose": "Force one bot mode.",
                "body": {"cmd": "bot_mode", "bot_key": example_bot_key, "mode": "manage_only"},
                "fields": {"mode": "manage_only | trading | sleep"},
            },
        ],
        "related_endpoints": {
            "live_status": "GET /engine/status/live",
            "bots": "GET /bots",
            "bot_detail": "GET /bots/{bot_key}",
            "bot_shortcut": "POST /bots/{bot_key}/cmd",
        },
    }


@app.post(
    "/notifications/test",
    summary="Send a test notification",
    description=(
        "Sends a test message through Tracy's configured notification channels. "
        "Use this after editing NOTIFY_CHANNEL, Discord webhook, or SMTP env values. "
        "Set channel to discord, email, or discord,email. If channel is omitted, "
        "the endpoint uses NOTIFY_CHANNEL from env."
    ),
)
def notifications_test(payload: NotificationTestPayload):
    """
    Test Discord/email delivery without waiting for a bot event.

    Body fields:
      - message: notification body
      - subject: email subject; required if channel includes email
      - channel: discord, email, or discord,email; defaults to NOTIFY_CHANNEL
      - meta: optional details appended under the message
    """
    infra = get_infra()

    try:
        notify_cfg = NotificationConfig.load()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Notification config invalid: {e}")

    channel = (payload.channel or notify_cfg.channel or "").strip().lower()
    channels = [x.strip().lower() for x in channel.split(",") if x.strip()]
    if not channels:
        raise HTTPException(status_code=400, detail="Missing notification channel")

    unknown = [x for x in channels if x not in ("discord", "email")]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown notification channel(s): {', '.join(unknown)}")

    if "email" in channels and not (payload.subject or "").strip():
        raise HTTPException(status_code=400, detail="subject is required when channel includes email")

    notifier = NotificationHub.from_config(notify_cfg, infra.engine.logger)

    missing_registered = [x for x in channels if x not in notifier.list_channels()]
    if missing_registered:
        raise HTTPException(
            status_code=400,
            detail=f"Notification channel(s) not registered from env config: {', '.join(missing_registered)}",
        )

    try:
        result = notifier.send(
            payload.message,
            channel=",".join(channels),
            meta=payload.meta,
            subject=payload.subject,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Notification send failed: {e}")

    return {
        "ok": bool(result.get("ok")),
        "sent_to": channels,
        "result": result,
        "subject": payload.subject,
        "message": payload.message,
        "meta": payload.meta,
        "hint": "If ok is false, inspect result.channels for the failing provider.",
    }


@app.get(
    "/notifications",
    summary="Notification API helper",
    description="Shows how to configure and test Tracy notification channels.",
)
def notifications_help():
    try:
        notify_cfg = NotificationConfig.load()
        configured_channels = [x.strip() for x in notify_cfg.channel.split(",") if x.strip()]
        config_error = None
    except Exception as e:
        configured_channels = []
        config_error = str(e)

    return {
        "ok": config_error is None,
        "configured_channels": configured_channels,
        "config_error": config_error,
        "env": {
            "NOTIFY_CHANNEL": "discord,email",
            "DISCORD_WEBHOOK_URL": "required if NOTIFY_CHANNEL includes discord",
            "SMTP_HOST": "required if NOTIFY_CHANNEL includes email",
            "SMTP_PORT": "required if NOTIFY_CHANNEL includes email, commonly 587 for starttls or 465 for ssl",
            "SMTP_SECURITY": "starttls | ssl | none",
            "SMTP_USER": "required if NOTIFY_CHANNEL includes email",
            "SMTP_PASS": "required if NOTIFY_CHANNEL includes email",
            "EMAIL_FROM": "sender email address",
            "EMAIL_TO": "one or more recipients, comma-separated",
        },
        "test_endpoint": {
            "method": "POST",
            "path": "/notifications/test",
            "headers": {
                "x-api-key": "required when TRACY_API_KEY is set",
                "content-type": "application/json",
            },
            "body": {
                "channel": "discord,email",
                "subject": "Tracy test notification",
                "message": "This is a test from the Tracy API.",
                "meta": {
                    "source": "api",
                    "purpose": "verify notification setup",
                },
            },
            "notes": [
                "channel can be discord, email, or discord,email",
                "subject is required when channel includes email",
                "if channel is omitted, NOTIFY_CHANNEL from env is used",
            ],
        },
    }


@app.post("/engine/cmd")
def engine_cmd(payload: Dict[str, Any]):
    """
    Push a command into the engine command queue (Redis list).

    Supported engine commands:
      {"cmd":"start"}
      {"cmd":"stop","who":"user|admin|system"}
      {"cmd":"panic","reason":"manual"}

    Supported bot commands:
      {"cmd":"bot_stop","bot_key":"...","who":"admin|user|system"}
      {"cmd":"bot_resume","bot_key":"..."}
      {"cmd":"bot_sleep","bot_key":"...","seconds":300}
      {"cmd":"bot_mode","bot_key":"...","mode":"manage_only|trading|sleep"}
    """
    infra = get_infra()

    queue_key = infra.cache.key("engine:cmd")
    known_bot_keys = _live_bot_keys(infra)
    envelope = _validate_engine_command(payload, known_bot_keys=known_bot_keys)

    try:
        infra.cache.client().lpush(queue_key, json.dumps(envelope))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to push command: {e}")

    return {
        "ok": True,
        "queued": True,
        "queue_key": queue_key,
        "command": envelope,
        "known_bot_keys": known_bot_keys,
        "hint": "Use GET /engine/commands for examples and helper text.",
    }


@app.post("/bots/{bot_key}/cmd")
def bot_cmd(bot_key: str, payload: Dict[str, Any]):
    """
    Per-bot runtime control (engine must be running).
    Payload examples:
      {"cmd":"stop","who":"admin|user|system"}
      {"cmd":"sleep","seconds":300}
      {"cmd":"mode","mode":"manage_only|trading|sleep"}
      {"cmd":"resume"}
    """
    infra = get_infra()

    cmd = str(payload.get("cmd") or "").strip().lower()
    if not cmd:
        raise HTTPException(status_code=400, detail="Missing 'cmd'")

    queue_key = infra.cache.key("engine:cmd")
    known_bot_keys = _live_bot_keys(infra)

    command_map = {
        "stop": "bot_stop",
        "sleep": "bot_sleep",
        "mode": "bot_mode",
        "resume": "bot_resume",
    }
    if cmd not in command_map:
        raise HTTPException(status_code=400, detail="Unsupported bot cmd. Use stop|sleep|mode|resume")

    normalized = dict(payload)
    normalized["cmd"] = command_map[cmd]
    normalized["bot_key"] = bot_key
    env = _validate_engine_command(normalized, known_bot_keys=known_bot_keys)

    try:
        infra.cache.client().lpush(queue_key, json.dumps(env))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to push bot command: {e}")

    return {
        "ok": True,
        "queued": True,
        "queue_key": queue_key,
        "command": env,
        "known_bot_keys": known_bot_keys,
    }


@app.get("/bots")
def bots_list():
    infra = get_infra()
    redis_key, data, ttl = _live_status(infra)

    bots = (data or {}).get("bots") or []

    return {
        "ok": True,
        "source": "redis",
        "redis_key": redis_key,
        "ttl": ttl,
        "bots_count": len(bots),
        "bots": bots,
    }


@app.get("/bots/{bot_key}")
def bot_detail(bot_key: str):
    infra = get_infra()
    redis_key, data, ttl = _live_status(infra)

    bots = (data or {}).get("bots") or []
    for b in bots:
        if str(b.get("bot_key")) == bot_key:
            return {
                "ok": True,
                "source": "redis",
                "redis_key": redis_key,
                "ttl": ttl,
                "bot": b,
            }

    raise HTTPException(status_code=404, detail=f"Bot not found: {bot_key}")


@app.get("/threads")
def threads_status():
    infra = get_infra()
    redis_key, data, ttl = _live_status(infra)

    threads = (data or {}).get("thread_status") or []

    return {
        "ok": True,
        "source": "redis",
        "redis_key": redis_key,
        "ttl": ttl,
        "threads_count": len(threads),
        "threads": threads,
    }


@app.get("/positions")
def positions_list(
    limit: int = 500,
    symbol: str | None = None,
    magic: int | None = None,
    status: str | None = None,
):
    infra = get_infra()

    limit = max(1, min(int(limit), 5000))
    if status is not None:
        status = str(status).strip().lower() or None
    if symbol is not None:
        symbol = str(symbol).strip().upper() or None

    items = infra.dbm.fetch_positions(
        limit=limit,
        symbol=symbol,
        magic=magic,
        status=status,
    )

    return {
        "ok": True,
        "source": "db",
        "bot_name": infra.bot_name,
        "filters": {
            "limit": limit,
            "symbol": symbol,
            "magic": magic,
            "status": status,
        },
        "count": len(items),
        "positions": items,
    }


@app.get("/positions/{bot_key}")
def positions_by_bot(
    bot_key: str,
    limit: int = 500,
    status: str | None = None,
    symbol: str | None = None,
):
    infra = get_infra()

    limit = max(1, min(int(limit), 5000))
    if status is not None:
        status = str(status).strip().lower() or None
    if symbol is not None:
        symbol = str(symbol).strip().upper() or None

    live_bot = _live_bot(infra, bot_key)
    owned_magics = []
    if live_bot:
        owned_magics = [int(m) for m in (live_bot.get("owned_magics") or []) if int(m) != 0]

    items = infra.dbm.fetch_positions_for_bot_key(
        bot_key=bot_key,
        limit=limit,
        status=status,
        symbol=symbol,
        magics=owned_magics,
    )

    return {
        "ok": True,
        "source": "db",
        "bot_name": infra.bot_name,
        "bot_key": bot_key,
        "live_bot_found": live_bot is not None,
        "filters": {
            "limit": limit,
            "status": status,
            "symbol": symbol,
            "owned_magics": owned_magics,
        },
        "count": len(items),
        "positions": items,
    }


@app.get("/orders")
def orders_list(
    limit: int = 500,
    symbol: str | None = None,
    magic: int | None = None,
    status: str | None = None,
):
    infra = get_infra()

    limit = max(1, min(int(limit), 5000))
    if status is not None:
        status = str(status).strip().lower() or None
    if symbol is not None:
        symbol = str(symbol).strip().upper() or None

    items = infra.dbm.fetch_orders(
        limit=limit,
        symbol=symbol,
        magic=magic,
        status=status,
    )

    return {
        "ok": True,
        "source": "db",
        "bot_name": infra.bot_name,
        "filters": {
            "limit": limit,
            "symbol": symbol,
            "magic": magic,
            "status": status,
        },
        "count": len(items),
        "orders": items,
    }


@app.get("/orders/{bot_key}")
def orders_by_bot(
    bot_key: str,
    limit: int = 500,
    status: str | None = None,
    symbol: str | None = None,
):
    infra = get_infra()

    limit = max(1, min(int(limit), 5000))
    if status is not None:
        status = str(status).strip().lower() or None
    if symbol is not None:
        symbol = str(symbol).strip().upper() or None

    live_bot = _live_bot(infra, bot_key)
    owned_magics = []
    if live_bot:
        owned_magics = [int(m) for m in (live_bot.get("owned_magics") or []) if int(m) != 0]

    items = infra.dbm.fetch_orders_for_bot_key(
        bot_key=bot_key,
        limit=limit,
        status=status,
        symbol=symbol,
        magics=owned_magics,
    )

    return {
        "ok": True,
        "source": "db",
        "bot_name": infra.bot_name,
        "bot_key": bot_key,
        "live_bot_found": live_bot is not None,
        "filters": {
            "limit": limit,
            "status": status,
            "symbol": symbol,
            "owned_magics": owned_magics,
        },
        "count": len(items),
        "orders": items,
    }
