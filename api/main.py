# api/main.py
from __future__ import annotations
import time
import uuid
from typing import Any, Dict
import json
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse

from api.deps import init_infra, close_infra, get_infra, ready_checks
from tracy.core.app_logger import AppLogger

app = FastAPI()


def _env_bool(key: str, default: bool = True) -> bool:
    v = (os.getenv(key, "") or "").strip().lower()
    if not v:
        return bool(default)
    return v in ("1", "true", "yes", "y", "on")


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
                # ✅ Do NOT crash API if engine fails to start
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
        "hint": "Use /ready, /engine/status, /engine/start, /engine/stop, /engine/logs",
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


@app.get("/engine")
def engine_root():
    return {"ok": True, "hint": "Use /engine/status, /engine/start, /engine/stop, /engine/restart, /engine/logs"}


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


@app.post("/engine/cmd")
def engine_cmd(payload: Dict[str, Any]):
    """
    Push a command into the engine command queue (Redis list).

    Engine listener supports:
      {"cmd":"start"}
      {"cmd":"stop","who":"user|admin|system"}
      {"cmd":"panic","reason":"manual"}
    """
    infra = get_infra()

    cmd = str(payload.get("cmd", "")).strip().lower()
    if not cmd:
        raise HTTPException(status_code=400, detail="Missing 'cmd'")

    allowed = {"start", "stop", "panic"}
    if cmd not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported cmd '{cmd}'. Allowed: {sorted(allowed)}",
        )

    queue_key = infra.cache.key("engine:cmd")

    envelope: Dict[str, Any] = {"cmd": cmd}

    if cmd == "stop":
        envelope["who"] = (payload.get("who") or "user")
    elif cmd == "panic":
        envelope["reason"] = (payload.get("reason") or "manual panic")

    try:
        infra.cache.client().lpush(queue_key, json.dumps(envelope))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to push command: {e}")

    return {
        "ok": True,
        "queued": True,
        "queue_key": queue_key,
        "command": envelope,
    }


def _live_status(infra):
    redis_key = infra.cache.key("engine:status")
    data = infra.cache.get_json(redis_key)
    ttl = infra.cache.ttl(redis_key)
    return redis_key, data, ttl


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

    if cmd == "stop":
        env = {"cmd": "bot_stop", "bot_key": bot_key, "who": payload.get("who") or "admin"}
    elif cmd == "sleep":
        env = {"cmd": "bot_sleep", "bot_key": bot_key, "seconds": int(payload.get("seconds") or 0)}
    elif cmd == "mode":
        env = {"cmd": "bot_mode", "bot_key": bot_key, "mode": payload.get("mode") or ""}
    elif cmd == "resume":
        env = {"cmd": "bot_resume", "bot_key": bot_key}
    else:
        raise HTTPException(status_code=400, detail="Unsupported bot cmd. Use stop|sleep|mode|resume")

    try:
        infra.cache.client().lpush(queue_key, json.dumps(env))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to push bot command: {e}")

    return {"ok": True, "queued": True, "queue_key": queue_key, "command": env}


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

    items = infra.dbm.fetch_positions_for_bot_key(
        bot_key=bot_key,
        limit=limit,
        status=status,
        symbol=symbol,
    )

    return {
        "ok": True,
        "source": "db",
        "bot_name": infra.bot_name,
        "bot_key": bot_key,
        "filters": {"limit": limit, "status": status, "symbol": symbol},
        "count": len(items),
        "positions": items,
    }
