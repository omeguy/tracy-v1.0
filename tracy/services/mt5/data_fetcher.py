from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional
import threading

import pandas as pd

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None


@dataclass(slots=True)
class DataFetcher:
    """
    MT5 market data fetcher.

    Rules:
    - Does NOT call mt5.initialize() or mt5.login().
    - Assumes MT5 is already connected.
    - Returns list[dict] by default, or pandas DataFrame when as_df=True.
    """

    logger: Any
    lock: threading.RLock = field(default_factory=threading.RLock)

    # ----------------------------
    # Basics
    # ----------------------------
    def _err(self) -> str:
        if mt5 is None:
            return "[MT5_MISSING] MetaTrader5 module not available"
        try:
            code, msg = mt5.last_error()
            return f"[{code}] {msg}"
        except Exception as e:
            return f"[last_error_exception:{e}]"

    def _ensure_connected(self) -> bool:
        if mt5 is None:
            return False
        try:
            return mt5.account_info() is not None
        except Exception:
            return False

    def _empty(self, *, as_df: bool):
        return pd.DataFrame() if as_df else []

    def ensure_symbol(self, symbol: str) -> bool:
        """
        Ensure symbol exists and is visible in MarketWatch.
        """
        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[DataFetcher] MT5 not connected. {self._err()}")
                return False

            try:
                info = mt5.symbol_info(symbol)
            except Exception as e:
                self.logger.error(f"[DataFetcher] symbol_info({symbol}) exception: {e}")
                return False

            if info is None:
                self.logger.error(f"[DataFetcher] Symbol not found: {symbol}. {self._err()}")
                return False

            if not info.visible:
                try:
                    selected = mt5.symbol_select(symbol, True)
                except Exception as e:
                    self.logger.error(f"[DataFetcher] symbol_select({symbol}) exception: {e}")
                    return False

                if not selected:
                    self.logger.error(f"[DataFetcher] symbol_select({symbol}) failed. {self._err()}")
                    return False

            return True

    # ----------------------------
    # Tick
    # ----------------------------
    def tick(self, symbol: str) -> Optional[Dict[str, Any]]:
        """
        Latest tick as dict.
        """
        with self.lock:
            if not self.ensure_symbol(symbol):
                return None

            try:
                t = mt5.symbol_info_tick(symbol)
            except Exception as e:
                self.logger.error(f"[DataFetcher] symbol_info_tick({symbol}) exception: {e}")
                return None

            if t is None:
                self.logger.warning(f"[DataFetcher] symbol_info_tick({symbol}) returned None. {self._err()}")
                return None

            return {
                "symbol": symbol,
                "time": int(t.time),
                "bid": float(t.bid),
                "ask": float(t.ask),
                "last": float(getattr(t, "last", 0.0)),
            }

    # ----------------------------
    # Rates
    # ----------------------------
    def rates_from_pos(
        self,
        symbol: str,
        timeframe: int,
        start_pos: int = 0,
        count: int = 200,
        as_df: bool = False,
    ):
        """
        Candles from position.
        Returns: list[dict] OR DataFrame
        """
        with self.lock:
            if not self.ensure_symbol(symbol):
                return self._empty(as_df=as_df)

            try:
                rates = mt5.copy_rates_from_pos(symbol, timeframe, start_pos, count)
            except Exception as e:
                self.logger.error(f"[DataFetcher] copy_rates_from_pos({symbol}) exception: {e}")
                return self._empty(as_df=as_df)

            if rates is None or len(rates) == 0:
                self.logger.warning(f"[DataFetcher] No rates returned for {symbol}. {self._err()}")
                return self._empty(as_df=as_df)

            if as_df:
                return pd.DataFrame(rates)

            return [dict(r) for r in rates]

    def rates_range(
        self,
        symbol: str,
        timeframe: int,
        date_from: datetime,
        date_to: datetime,
        as_df: bool = False,
    ):
        """
        Candles by datetime range.
        Returns: list[dict] OR DataFrame
        """
        with self.lock:
            if not self.ensure_symbol(symbol):
                return self._empty(as_df=as_df)

            try:
                rates = mt5.copy_rates_range(symbol, timeframe, date_from, date_to)
            except Exception as e:
                self.logger.error(f"[DataFetcher] copy_rates_range({symbol}) exception: {e}")
                return self._empty(as_df=as_df)

            if rates is None or len(rates) == 0:
                self.logger.warning(f"[DataFetcher] No rates in range for {symbol}. {self._err()}")
                return self._empty(as_df=as_df)

            if as_df:
                return pd.DataFrame(rates)

            return [dict(r) for r in rates]
