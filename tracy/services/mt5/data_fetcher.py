from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional
import threading

import MetaTrader5 as mt5
import pandas as pd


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
        code, msg = mt5.last_error()
        return f"[{code}] {msg}"

    def ensure_symbol(self, symbol: str) -> bool:
        """
        Ensure symbol exists and is visible in MarketWatch.
        """
        with self.lock:
            if mt5.account_info() is None:
                self.logger.error(f"[DataFetcher] MT5 not connected. {self._err()}")
                return False

            info = mt5.symbol_info(symbol)
            if info is None:
                self.logger.error(f"[DataFetcher] Symbol not found: {symbol}. {self._err()}")
                return False

            if not info.visible:
                if not mt5.symbol_select(symbol, True):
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

            t = mt5.symbol_info_tick(symbol)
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
                return pd.DataFrame() if as_df else []

            rates = mt5.copy_rates_from_pos(symbol, timeframe, start_pos, count)
            if rates is None or len(rates) == 0:
                self.logger.warning(f"[DataFetcher] No rates returned for {symbol}. {self._err()}")
                return pd.DataFrame() if as_df else []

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
                return pd.DataFrame() if as_df else []

            rates = mt5.copy_rates_range(symbol, timeframe, date_from, date_to)
            if rates is None or len(rates) == 0:
                self.logger.warning(f"[DataFetcher] No rates in range for {symbol}. {self._err()}")
                return pd.DataFrame() if as_df else []

            if as_df:
                return pd.DataFrame(rates)

            return [dict(r) for r in rates]
