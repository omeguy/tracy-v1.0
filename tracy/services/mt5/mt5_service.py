# services/mt5/mt5_service.py
from __future__ import annotations
import traceback

from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple
import time
import threading

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None

from tracy.config.setup_config import MT5Config, TradingConfig


@dataclass(slots=True)
class MT5Service:
    """
    MT5 connector for Tracy engine.

    Principles:
    - Config objects are READ-ONLY (your configs are frozen)
    - Runtime overrides (credentials/markets) live inside this service
    - All MT5 calls guarded by a lock

    Safe import:
    - If MetaTrader5 isn't installed, this module can still import.
    - Any runtime call that needs MT5 will fail gracefully with logs.
    """

    mt5cfg: MT5Config
    tradecfg: TradingConfig
    logger: Any

    max_retries: int = 3
    retry_delay: int = 3

    is_connected: bool = field(default=False, init=False)

    # Runtime flags
    is_forex_open: bool = field(default=False, init=False)
    is_crypto_open: bool = field(default=False, init=False)
    is_stocks_open: bool = field(default=False, init=False)
    market_status_data: List[Dict[str, Any]] = field(default_factory=list, init=False)

    # Runtime overrides (DO NOT mutate frozen configs)
    _login_override: Optional[int] = field(default=None, init=False, repr=False)
    _password_override: Optional[str] = field(default=None, init=False, repr=False)
    _server_override: Optional[str] = field(default=None, init=False, repr=False)
    _markets_override: Optional[List[str]] = field(default=None, init=False, repr=False)

    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    @property
    def mt5_lock(self) -> threading.RLock:
        """
        Shared process-wide MT5 lock for helper services.
        MT5 is process-global, so order/data/history helpers should use this same lock.
        """
        return self._lock

    # ---------------------------------------------------------
    # MT5 availability
    # ---------------------------------------------------------
    def _mt5_available(self) -> bool:
        return mt5 is not None

    def _require_mt5(self, *, where: str) -> bool:
        if mt5 is None:
            self.logger.error(f"[MT5Service] MetaTrader5 module not available (required for {where})")
            self.is_connected = False
            return False
        return True

    def _err(self) -> str:
        if mt5 is None:
            return "[MT5_MISSING] MetaTrader5 module not available"
        try:
            code, msg = mt5.last_error()
            return f"[{code}] {msg}"
        except Exception as e:
            return f"[last_error_exception:{e}]"

    def _shutdown_terminal_locked(self, *, log: bool = False) -> None:
        """
        Best-effort MT5 shutdown.
        Call only while holding self._lock, or before any competing MT5 calls exist.
        """
        if mt5 is None:
            self.is_connected = False
            return

        was_connected = bool(self.is_connected)
        try:
            mt5.shutdown()
        except Exception as e:
            if log:
                self.logger.warning(f"[MT5] shutdown() warning: {e}")
        finally:
            self.is_connected = False

        if log and was_connected:
            self.logger.info("[MT5] Disconnected.")

    # ---------------------------------------------------------
    # SIMPLE / HARD-CODED CONSTRUCTOR (for quick tests)
    # ---------------------------------------------------------
    @classmethod
    def from_values(
        cls,
        *,
        login: int,
        password: str,
        server: str,
        markets: Optional[List[str]] = None,
        symbols: Optional[List[str]] = None,
        logger: Any,
        max_retries: int = 3,
        retry_delay: int = 3,
    ) -> "MT5Service":
        """
        Build MT5Service without manually constructing MT5Config/TradingConfig.
        Good for quick tests.
        """
        mt5cfg = MT5Config(login=login, password=password, server=server)

        tradecfg = TradingConfig(
            markets=markets or [],
        )

        return cls(
            mt5cfg=mt5cfg,
            tradecfg=tradecfg,
            logger=logger,
            max_retries=max_retries,
            retry_delay=retry_delay,
        )

    # ---------------------------------------------------------
    # Runtime getters (use overrides if present)
    # ---------------------------------------------------------
    def _login(self) -> Optional[int]:
        return self._login_override if self._login_override is not None else self.mt5cfg.login

    def _password(self) -> str:
        return self._password_override if self._password_override is not None else self.mt5cfg.password

    def _server(self) -> str:
        return self._server_override if self._server_override is not None else self.mt5cfg.server

    def _markets(self) -> List[str]:
        if self._markets_override is not None:
            return self._markets_override
        return self.tradecfg.markets or []

    # ---------------------------------------------------------
    # Optional runtime overrides
    # ---------------------------------------------------------
    def set_credentials(self, *, login: int, password: str, server: str) -> None:
        with self._lock:
            self._shutdown_terminal_locked(log=False)
            self._login_override = login
            self._password_override = password
            self._server_override = server

    def set_markets(self, markets: List[str]) -> None:
        with self._lock:
            self._markets_override = list(markets)

    # ---------------------------------------------------------
    # CONNECT
    # ---------------------------------------------------------
    def connect(self) -> bool:
        if not self._require_mt5(where="connect"):
            return False

        acc = self._login()
        pwd = self._password()
        srv = self._server()

        if acc is None or not pwd or not srv:
            self.logger.error("[MT5] Missing or incomplete credentials.")
            return False

        with self._lock:
            for attempt in range(1, self.max_retries + 1):
                try:
                    self.logger.info(f"[MT5] Connecting (attempt {attempt}/{self.max_retries})...")

                    # Clean previous or half-initialized sessions before every attempt.
                    self._shutdown_terminal_locked(log=False)

                    if not mt5.initialize():
                        code, msg = mt5.last_error()
                        self.logger.error(f"[MT5] initialize() failed [{code}] {msg}")
                        raise RuntimeError(msg)

                    if not mt5.login(acc, pwd, srv):
                        code, msg = mt5.last_error()
                        self.logger.error(f"[MT5] login({acc}) failed [{code}] {msg}")
                        self._shutdown_terminal_locked(log=False)
                        raise RuntimeError(msg)

                    info = mt5.account_info()
                    if info:
                        masked = ("*" * (len(str(info.login)) - 4)) + str(info.login)[-4:]
                        self.logger.info(
                            f"[MT5] Login success: account={masked}, "
                            f"name={getattr(info,'name',None)}, server={getattr(info,'server',None)}"
                        )

                    self.is_connected = True
                    return True

                except Exception as e:
                    self._shutdown_terminal_locked(log=False)
                    self.logger.error(f"[MT5] Connect attempt failed: {e}")
                    if attempt < self.max_retries:
                        self.logger.info(f"[MT5] Retrying in {self.retry_delay}s...")
                        time.sleep(self.retry_delay)

            self.logger.error("[MT5] All connect attempts failed.")
            return False

    # ---------------------------------------------------------
    # ENSURE CONNECTION (auto reconnect)
    # ---------------------------------------------------------
    def ensure_connection(self) -> bool:
        if not self._require_mt5(where="ensure_connection"):
            return False

        with self._lock:
            if self.is_connected:
                try:
                    if mt5.account_info() is not None:
                        return True
                except Exception:
                    pass

            self.is_connected = False
            return self.connect()

    # ---------------------------------------------------------
    # HEALTH CHECK
    # ---------------------------------------------------------
    def check_connection(self) -> bool:
        if not self._require_mt5(where="check_connection"):
            return False

        with self._lock:
            if not self.is_connected:
                self.logger.warning("[MT5] check_connection(): not connected.")
                return False

            try:
                info = mt5.account_info()
                if info is None:
                    code, msg = mt5.last_error()
                    self.logger.error(f"[MT5] Health check failed [{code}] {msg}")
                    self.is_connected = False
                    return self.connect()
                return True

            except Exception as e:
                self.logger.error(f"[MT5] Exception during health check: {e}")
                self.is_connected = False
                return False

    # ---------------------------------------------------------
    # SYMBOL PREP
    # ---------------------------------------------------------
    def ensure_symbol(self, symbol: str) -> bool:
        if not self._require_mt5(where="ensure_symbol"):
            return False

        with self._lock:
            if not self.ensure_connection():
                self.logger.error("[MT5] ensure_symbol(): not connected.")
                return False

            info = mt5.symbol_info(symbol)
            if info is None:
                self.logger.error(f"[MT5] Symbol not found: {symbol}")
                return False

            if not info.visible:
                if not mt5.symbol_select(symbol, True):
                    code, msg = mt5.last_error()
                    self.logger.error(f"[MT5] symbol_select({symbol}) failed [{code}] {msg}")
                    return False

            return True

    # ---------------------------------------------------------
    # MARKET STATUS (UPDATED: adds time-to-open/close fields)
    # ---------------------------------------------------------
    @staticmethod
    def _ceil_minutes(delta_seconds: float) -> int:
        # ceil to avoid "0 minutes" while seconds still remain
        return max(0, int((delta_seconds + 59) // 60))

    def _next_weekday(self, dt_utc: datetime) -> datetime:
        """Move forward to the next Mon-Fri day (keeps time)."""
        out = dt_utc
        while out.weekday() in (5, 6):  # Sat/Sun
            out += timedelta(days=1)
        return out

    def _next_occurrence_utc(self, now_utc: datetime, *, weekday: int, hour: int, minute: int) -> datetime:
        """
        Next occurrence of weekday@hour:minute in UTC.
        weekday: Mon=0 .. Sun=6
        """
        base = now_utc.replace(second=0, microsecond=0)
        days_ahead = (weekday - base.weekday()) % 7
        candidate = (base + timedelta(days=days_ahead)).replace(hour=hour, minute=minute)
        if candidate <= base:
            candidate += timedelta(days=7)
        return candidate

    def _stocks_next_open_utc(self, now_utc: datetime) -> datetime:
        """Rough US equities open: 13:30 UTC Mon-Fri."""
        base = now_utc.replace(second=0, microsecond=0)

        d = self._next_weekday(base)  # weekend -> weekday
        open_today = d.replace(hour=13, minute=30)

        if base <= open_today and d.weekday() in (0, 1, 2, 3, 4):
            return open_today

        d = self._next_weekday(d + timedelta(days=1))
        return d.replace(hour=13, minute=30)

    def _stocks_next_close_utc(self, now_utc: datetime) -> datetime:
        """Rough US equities close: 20:00 UTC Mon-Fri (next trading close)."""
        base = now_utc.replace(second=0, microsecond=0)

        if base.weekday() in (5, 6):
            d = self._next_weekday(base)
            return d.replace(hour=20, minute=0)

        close_today = base.replace(hour=20, minute=0)
        if base < close_today:
            return close_today

        d = self._next_weekday(base + timedelta(days=1))
        return d.replace(hour=20, minute=0)

    def check_market_status(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        markets = self._markets()

        now_utc = (now or datetime.utcnow()).replace(tzinfo=timezone.utc, second=0, microsecond=0)
        weekday = now_utc.weekday()
        hour = now_utc.hour
        minute = now_utc.minute

        results: List[Dict[str, Any]] = []

        for m in markets:
            m = (m or "").lower().strip()
            if not m:
                continue

            is_open = False
            next_open_utc: Optional[datetime] = None
            next_close_utc: Optional[datetime] = None

            if m == "forex":
                # Rough FX: opens Sun 22:00 UTC, closes Fri 22:00 UTC
                is_open = (
                    (weekday == 6 and hour >= 22)
                    or (weekday in (0, 1, 2, 3))
                    or (weekday == 4 and hour < 22)
                )

                if is_open:
                    # If today is Fri, next "Fri 22:00" must be TODAY (not next week).
                    if weekday == 4:
                        next_close_utc = now_utc.replace(hour=22, minute=0)
                    else:
                        next_close_utc = self._next_occurrence_utc(now_utc, weekday=4, hour=22, minute=0)
                else:
                    next_open_utc = self._next_occurrence_utc(now_utc, weekday=6, hour=22, minute=0)

            elif m == "crypto":
                is_open = True
                # crypto has no close in this model

            elif m == "stocks":
                # Rough US equities: 13:30-20:00 UTC, Mon-Fri
                if weekday in (0, 1, 2, 3, 4):
                    after_open = (hour > 13) or (hour == 13 and minute >= 30)
                    before_close = (hour < 20)  # 20:00 is closed
                    is_open = after_open and before_close

                if is_open:
                    # next close is today 20:00 UTC
                    next_close_utc = now_utc.replace(hour=20, minute=0)
                else:
                    # when closed, provide next open
                    next_open_utc = self._stocks_next_open_utc(now_utc)

            else:
                self.logger.warning(f"[MT5] Unknown market '{m}'")

            minutes_to_close: Optional[int] = None
            minutes_to_open: Optional[int] = None

            if next_close_utc is not None:
                minutes_to_close = self._ceil_minutes((next_close_utc - now_utc).total_seconds())

            if next_open_utc is not None:
                minutes_to_open = self._ceil_minutes((next_open_utc - now_utc).total_seconds())

            results.append(
                {
                    "market": m,
                    "is_open": bool(is_open),
                    "asof_utc": now_utc.isoformat(),
                    "minutes_to_close": minutes_to_close,
                    "next_close_utc": next_close_utc.isoformat() if next_close_utc else None,
                    "minutes_to_open": minutes_to_open,
                    "next_open_utc": next_open_utc.isoformat() if next_open_utc else None,
                }
            )

        return results

    def update_market_status(self):
        try:
            data = self.check_market_status()
            self.market_status_data = data

            # reset flags
            self.is_forex_open = False
            self.is_crypto_open = False
            self.is_stocks_open = False

            for item in data:
                m = item.get("market")
                flag = bool(item.get("is_open"))

                if m == "forex":
                    self.is_forex_open = flag
                elif m == "crypto":
                    self.is_crypto_open = flag
                elif m == "stocks":
                    self.is_stocks_open = flag

        except Exception as e:
            self.logger.error(f"[MT5] update_market_status() error: {e}")

    # ---------------------------------------------------------
    # ACCOUNT INFO
    # ---------------------------------------------------------
    def account_info(self) -> Optional[Any]:
        if not self._require_mt5(where="account_info"):
            return None

        with self._lock:
            if not self.ensure_connection():
                self.logger.error("[MT5] account_info(): not connected.")
                return None

            try:
                info = mt5.account_info()
                if info is None:
                    code, msg = mt5.last_error()
                    self.logger.error(f"[MT5] account_info() returned None [{code}] {msg}")
                    return None
                return info
            except Exception as e:
                self.logger.error(f"[MT5] account_info() exception: {e}")
                return None

    def account_snapshot(self) -> Dict[str, Any]:
        info = self.account_info()
        if not info:
            return {"ok": False, "error": "no_account_info"}

        return {
            "ok": True,
            "ts": datetime.now(timezone.utc).isoformat(),
            "login": getattr(info, "login", None),
            "balance": float(getattr(info, "balance", 0.0)),
            "equity": float(getattr(info, "equity", 0.0)),
            "profit": float(getattr(info, "profit", 0.0)),
            "margin": float(getattr(info, "margin", 0.0)),
            "margin_free": float(getattr(info, "margin_free", 0.0)),
            "leverage": int(getattr(info, "leverage", 0)),
            "server": getattr(info, "server", None),
            "currency": getattr(info, "currency", None),
        }

    # ------------------------------------------------------------
    # MT5 native passthroughs (the ones BotNode expects)
    # ------------------------------------------------------------
    def positions_get(self, *, symbol: Optional[str] = None):
        """
        Wrapper for MetaTrader5.positions_get
        Returns:
          - tuple of positions (namedtuple) or None
        """
        if not self._require_mt5(where="positions_get"):
            return None

        with self._lock:
            if not self.ensure_connection():
                self.logger.error("[MT5Service] positions_get(): not connected.")
                return None

            try:
                if symbol:
                    return mt5.positions_get(symbol=str(symbol))
                return mt5.positions_get()
            except Exception as e:
                self.logger.error(f"[MT5Service] positions_get failed: {e}")
                self.logger.debug(traceback.format_exc())
                self.is_connected = False
                return None

    def orders_get(self, *, symbol: Optional[str] = None):
        """
        Wrapper for MetaTrader5.orders_get (pending orders).
        """
        if not self._require_mt5(where="orders_get"):
            return None

        with self._lock:
            if not self.ensure_connection():
                self.logger.error("[MT5Service] orders_get(): not connected.")
                return None

            try:
                if symbol:
                    return mt5.orders_get(symbol=str(symbol))
                return mt5.orders_get()
            except Exception as e:
                self.logger.error(f"[MT5Service] orders_get failed: {e}")
                self.logger.debug(traceback.format_exc())
                self.is_connected = False
                return None

    def symbol_info(self, symbol: str):
        """
        Wrapper for MetaTrader5.symbol_info with connection and lock handling.
        """
        if not self._require_mt5(where="symbol_info"):
            return None

        with self._lock:
            if not self.ensure_connection():
                self.logger.error("[MT5Service] symbol_info(): not connected.")
                return None

            try:
                return mt5.symbol_info(str(symbol).strip())
            except Exception as e:
                self.logger.error(f"[MT5Service] symbol_info({symbol}) failed: {e}")
                self.logger.debug(traceback.format_exc())
                self.is_connected = False
                return None

    def symbol_info_tick(self, symbol: str):
        """
        Wrapper for MetaTrader5.symbol_info_tick with connection and lock handling.
        """
        if not self._require_mt5(where="symbol_info_tick"):
            return None

        with self._lock:
            if not self.ensure_connection():
                self.logger.error("[MT5Service] symbol_info_tick(): not connected.")
                return None

            try:
                return mt5.symbol_info_tick(str(symbol).strip())
            except Exception as e:
                self.logger.error(f"[MT5Service] symbol_info_tick({symbol}) failed: {e}")
                self.logger.debug(traceback.format_exc())
                self.is_connected = False
                return None

    def last_error(self) -> Tuple[int, str]:
        """
        Wrapper for MetaTrader5.last_error
        Always returns a tuple (code, message).
        """
        if mt5 is None:
            return 0, "mt5_not_available"

        try:
            code, msg = mt5.last_error()
            return int(code or 0), str(msg or "")
        except Exception as e:
            self.logger.error(f"[MT5Service] last_error failed: {e}")
            return 0, f"last_error_exception:{e}"

    # ---------------------------------------------------------
    # DISCONNECT
    # ---------------------------------------------------------
    def disconnect(self):
        if mt5 is None:
            # Nothing to shutdown, but mark state cleanly
            self.is_connected = False
            return

        with self._lock:
            self._shutdown_terminal_locked(log=True)

    def shutdown(self):
        self.disconnect()

    def __del__(self):
        try:
            self.disconnect()
        except Exception:
            pass
