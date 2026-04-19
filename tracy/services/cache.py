# services/cache.py

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional, Dict, Tuple, List

import redis

from tracy.config.setup_config import RedisConfig  # ✅ RedisConfig lives here


class CacheError(Exception):
    pass


# ---------------------------------------------------------
# Lua: release lock only if token matches
# ---------------------------------------------------------
_UNLOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
  return redis.call("DEL", KEYS[1])
else
  return 0
end
"""


# ---------------------------------------------------------
# Lua: refresh lock only if token matches (renew TTL safely)
# ---------------------------------------------------------
_REFRESH_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
  return redis.call("EXPIRE", KEYS[1], ARGV[2])
else
  return 0
end
"""


@dataclass(slots=True)
class Cache:
    """
    Redis wrapper that:
      - uses ONE connection pool per bot process
      - builds consistent keys via RedisConfig (namespace + bot_name)
      - supports JSON caching, counters, heartbeat
      - supports token-safe locks (acquire/release/refresh)

    ✅ Position caching:
      - position snapshot key is symbol-scoped:
          <ns>:<bot>:pos:<SYMBOL>:<ticket>
      - open ticket registry is symbol-scoped (Redis SET):
          <ns>:<bot>:pos_open:<SYMBOL>
    """
    cfg: RedisConfig
    logger: Any

    _pool: Optional[redis.ConnectionPool] = field(init=False, default=None, repr=False)
    _unlock_script: Optional[redis.client.Script] = field(init=False, default=None, repr=False)
    _refresh_script: Optional[redis.client.Script] = field(init=False, default=None, repr=False)

    def __post_init__(self):
        try:
            self._pool = redis.ConnectionPool(
                host=self.cfg.host,
                port=self.cfg.port,
                db=self.cfg.db,
                password=self.cfg.password if self.cfg.password else None,
                decode_responses=True,
                max_connections=self.cfg.max_connections,
            )

            # Register scripts once per process
            r = self.client()
            self._unlock_script = r.register_script(_UNLOCK_LUA)
            self._refresh_script = r.register_script(_REFRESH_LUA)

            # Verify connection now (fail fast)
            self.ping()

            self.logger.info(
                f"[CACHE] Ready host={self.cfg.host} port={self.cfg.port} db={self.cfg.db} "
                f"ns={self.cfg.namespace} bot={self.cfg.bot_name} max_conns={self.cfg.max_connections}"
            )

        except Exception as e:
            self.logger.error(f"[CACHE] Init FAILED -> {e}")
            raise CacheError(str(e))

    # -------------------------
    # Low-level client
    # -------------------------
    def client(self) -> redis.Redis:
        if self._pool is None:
            raise CacheError("Redis pool not initialized")
        return redis.Redis(connection_pool=self._pool)

    def ping(self) -> bool:
        try:
            return bool(self.client().ping())
        except Exception as e:
            raise CacheError(f"Redis ping failed: {e}")

    def close(self) -> None:
        """Optional cleanup on shutdown."""
        try:
            if self._pool is not None:
                self._pool.disconnect(inuse_connections=True)
        except Exception as e:
            self.logger.error(f"[CACHE] Close warning -> {e}")

    # -------------------------
    # Key helper
    # -------------------------
    def key(self, *parts: str) -> str:
        return self.cfg.build_key(*parts)

    # -------------------------
    # Basic ops
    # -------------------------
    def get(self, key: str) -> Optional[str]:
        return self.client().get(key)

    def set(self, key: str, value: str, ttl: int = 0) -> None:
        """
        ttl=0 -> no expiry
        ttl>0 -> setex
        """
        r = self.client()
        if ttl and ttl > 0:
            r.setex(key, ttl, value)
        else:
            r.set(key, value)

    def delete(self, key: str) -> int:
        return int(self.client().delete(key))

    def ttl(self, key: str) -> int:
        return int(self.client().ttl(key))

    def incr(self, key: str) -> int:
        return int(self.client().incr(key))

    # -------------------------
    # JSON ops
    # -------------------------
    def set_json(self, key: str, data: Dict[str, Any], ttl: int = 0) -> None:
        self.set(key, json.dumps(data), ttl=ttl)

    def get_json(self, key: str) -> Optional[Dict[str, Any]]:
        raw = self.get(key)
        return json.loads(raw) if raw else None

    # -------------------------
    # Heartbeat
    # -------------------------
    def heartbeat(self, status: str = "running") -> None:
        hb_key = self.key("hb")
        payload = {
            "bot": self.cfg.bot_name,
            "status": status,
            "ts": int(time.time()),
        }
        self.set_json(hb_key, payload, ttl=int(self.cfg.hb_ttl))

    def get_heartbeat(self) -> Optional[Dict[str, Any]]:
        return self.get_json(self.key("hb"))

    # -------------------------
    # Counters / stats helpers
    # -------------------------
    def incr_stat(self, name: str) -> int:
        """
        Namespaced counter:
          tracy:<mode>:<bot>:stat:<name>
        """
        return self.incr(self.key("stat", name))

    # -------------------------
    # Token-safe Locks
    # -------------------------
    def acquire_lock(self, name: str, ttl: Optional[int] = None) -> Tuple[bool, Optional[str]]:
        """
        Returns (acquired, token)

        Lock key:
          <ns>:<bot>:lock:<name>

        Uses SET NX EX and stores a random token so release/refresh is safe.
        """
        r = self.client()
        lock_ttl = int(ttl) if ttl is not None else int(self.cfg.lock_ttl)
        lock_key = self.key("lock", name)

        token = uuid.uuid4().hex
        ok = r.set(lock_key, token, nx=True, ex=lock_ttl)
        return bool(ok), (token if ok else None)

    def release_lock(self, name: str, token: str) -> bool:
        """
        Releases only if token matches (prevents deleting someone else's lock).
        """
        if not token:
            return False

        lock_key = self.key("lock", name)
        if self._unlock_script is None:
            # Fallback (shouldn't happen)
            return bool(self.delete(lock_key))

        try:
            released = self._unlock_script(keys=[lock_key], args=[token])
            return bool(int(released))
        except Exception as e:
            self.logger.error(f"[CACHE] Release lock error -> {e}")
            return False

    def refresh_lock(self, name: str, token: str, ttl: Optional[int] = None) -> bool:
        """
        Extends TTL only if token matches current lock value.
        """
        if not token:
            return False

        lock_key = self.key("lock", name)
        lock_ttl = int(ttl) if ttl is not None else int(self.cfg.lock_ttl)

        if self._refresh_script is None:
            # Fallback (not ideal): do a safe check manually
            try:
                r = self.client()
                current = r.get(lock_key)
                if current != token:
                    return False
                r.expire(lock_key, lock_ttl)
                return True
            except Exception as e:
                self.logger.error(f"[CACHE] Refresh lock fallback error -> {e}")
                return False

        try:
            ok = self._refresh_script(keys=[lock_key], args=[token, lock_ttl])
            return bool(int(ok) == 1)
        except Exception as e:
            self.logger.error(f"[CACHE] Refresh lock error -> {e}")
            return False

    # =========================================================
    # ✅ Position cache helpers (symbol-scoped)
    # =========================================================
    def _pos_key(self, ticket: str, *, symbol: Optional[str] = None) -> str:
        # New key: <ns>:<bot>:pos:<SYMBOL>:<ticket>
        if symbol:
            return self.key("pos", str(symbol).upper(), str(ticket))
        # Legacy key: <ns>:<bot>:pos:<ticket>
        return self.key("pos", str(ticket))

    def cache_position(self, ticket: str, data: Dict[str, Any], *, symbol: Optional[str] = None) -> None:
        """
        Key:
          <ns>:<bot>:pos:<SYMBOL>:<ticket>   (preferred)
        TTL = cfg.pos_ttl (0 means no expiry)
        """
        pos_key = self._pos_key(ticket, symbol=symbol)
        self.set_json(pos_key, data, ttl=int(self.cfg.pos_ttl))

    def get_position(self, ticket: str, *, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Reads symbol-scoped key first (if symbol provided), then falls back to legacy key.
        """
        if symbol:
            v = self.get_json(self._pos_key(ticket, symbol=symbol))
            if v is not None:
                return v
        return self.get_json(self._pos_key(ticket, symbol=None))

    # =========================================================
    # ✅ Open tickets registry (symbol-scoped Redis SET)
    # =========================================================
    def _open_positions_key(self, *, symbol: str, scope: Optional[str] = None) -> str:
        """
        Open tickets registry (Redis SET)
        - legacy:   <ns>:<bot>:pos_open:<SYMBOL>
        - scoped:   <ns>:<bot>:pos_open:<SYMBOL>:<SCOPE>
        """
        sym = str(symbol).upper().strip()
        if scope:
            sc = str(scope).strip()
            return self.key("pos_open", sym, sc)
        return self.key("pos_open", sym)


    def add_open_ticket(self, ticket: str, *, symbol: str, scope: Optional[str] = None) -> None:
        self.client().sadd(self._open_positions_key(symbol=symbol, scope=scope), str(ticket))

    def remove_open_ticket(self, ticket: str, *, symbol: str, scope: Optional[str] = None) -> None:
        self.client().srem(self._open_positions_key(symbol=symbol, scope=scope), str(ticket))

    def get_open_tickets(self, *, symbol: str, scope: Optional[str] = None, limit: int = 5000) -> List[int]:
        members = self.client().smembers(self._open_positions_key(symbol=symbol, scope=scope)) or set()
        out: List[int] = []
        for x in members:
            try:
                out.append(int(x))
            except Exception:
                continue
        out.sort(reverse=True)
        return out[: int(limit)]


    # -------------------------
    # ✅ Standardized envelope writer
    # -------------------------
    def cache_position_snapshot(
        self,
        ticket: str,
        *,
        status: str,
        data: Dict[str, Any],
        raw: Optional[Dict[str, Any]] = None,
        ts: Optional[int] = None,
        symbol: Optional[str] = None,
        scope: Optional[str] = None,
        
    ) -> None:
        """
        Standard Redis shape for positions:

        {
        "ticket": 123,
        "status": "open|closed|failed|new",
        "data": {...},
        "raw": {...} | null,
        "ts": 1700000000
        }

        ✅ If symbol is provided:
        - stores snapshot under pos:<SYMBOL>:<ticket>
        - maintains pos_open:<SYMBOL> set (add on open, remove otherwise)
        """
        ticket_str = str(ticket).strip()

        envelope = {
            "ticket": int(ticket_str) if ticket_str.isdigit() else ticket_str,
            "status": str(status),
            "data": data,
            "raw": raw,
            "ts": int(ts) if ts is not None else int(time.time()),
        }

        # snapshot write
        self.cache_position(ticket_str, envelope, symbol=symbol)

        # open registry maintenance (only when we know symbol)
        if symbol:
            st = str(status).lower().strip()
            sym = str(symbol).upper()

            if st == "open":
                self.add_open_ticket(ticket_str, symbol=sym, scope=scope)
            else:
                if ticket_str:
                    self.remove_open_ticket(ticket_str, symbol=sym, scope=scope)
