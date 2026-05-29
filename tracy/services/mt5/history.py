from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Tuple
import threading

import pandas as pd

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None


@dataclass(slots=True)
class HistoryFetcher:
    """
    MT5 Positions + History fetcher (Ticket + Symbol hybrid)

    Policy:
    - Positions (OPEN):
        * If ticket is provided -> query by ticket (smallest), then verify symbol if provided
        * Else if symbol is provided -> query by symbol
        * Else -> query all
    - History (ORDERS/DEALS):
        * MUST use date_from/date_to
        * If symbol is provided -> use group=f"{symbol}*" to reduce MT5 pull
        * Then filter the resulting DataFrame by the relevant ticket/id
    """

    logger: Any
    lock: threading.RLock = field(default_factory=threading.RLock)

    # -------------------------
    # helpers
    # -------------------------
    def _err(self) -> Tuple[int, str]:
        if mt5 is None:
            return 0, "mt5_not_available"
        try:
            code, msg = mt5.last_error()
            return int(code or 0), str(msg or "")
        except Exception as e:
            return 0, f"last_error_exception:{e}"

    def _ensure_connected(self) -> bool:
        if mt5 is None:
            return False
        try:
            return mt5.account_info() is not None
        except Exception:
            return False

    def _positions_get(self, *, ticket: Optional[int] = None, symbol: Optional[str] = None):
        try:
            if ticket is not None:
                return mt5.positions_get(ticket=int(ticket))
            if symbol:
                return mt5.positions_get(symbol=str(symbol))
            return mt5.positions_get()
        except Exception as e:
            self.logger.error(f"[History] positions_get exception: {e}")
            return None

    def _history_deals_get(self, date_from: datetime, date_to: datetime, *, group: Optional[str] = None):
        try:
            return mt5.history_deals_get(date_from, date_to, group=group) if group else mt5.history_deals_get(date_from, date_to)
        except Exception as e:
            self.logger.error(f"[History] history_deals_get exception: {e}")
            return None

    def _history_orders_get(self, date_from: datetime, date_to: datetime, *, group: Optional[str] = None):
        try:
            return mt5.history_orders_get(date_from, date_to, group=group) if group else mt5.history_orders_get(date_from, date_to)
        except Exception as e:
            self.logger.error(f"[History] history_orders_get exception: {e}")
            return None

    def _empty_df(self) -> pd.DataFrame:
        return pd.DataFrame()

    def _group(self, symbol: Optional[str]) -> Optional[str]:
        if not symbol:
            return None
        s = symbol.strip()
        return f"{s}*" if s else None

    def _pos_col(self, df: pd.DataFrame) -> Optional[str]:
        # MT5 uses either position_id or position depending on build/broker
        for c in ("position_id", "position"):
            if c in df.columns:
                return c
        return None

    def _apply_int_filter(self, df: pd.DataFrame, col: str, value: Optional[int]) -> pd.DataFrame:
        if df.empty or value is None:
            return df
        if col not in df.columns:
            return self._empty_df()
        return df[df[col] == value].copy()

    # -------------------------
    # OPEN POSITIONS
    # -------------------------
    def positions_df(
        self,
        *,
        ticket: Optional[int] = None,
        symbol: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Open positions.

        Recommended behavior:
        - If ticket provided -> positions_get(ticket=ticket), then verify symbol if also provided
        - Else if symbol provided -> positions_get(symbol=symbol)
        - Else -> positions_get()
        """
        with self.lock:
            if not self._ensure_connected():
                code, msg = self._err()
                self.logger.error(f"[History] MT5 not connected [{code}] {msg}")
                return self._empty_df()

            if ticket is not None:
                pos = self._positions_get(ticket=ticket)
            elif symbol:
                pos = self._positions_get(symbol=symbol)
            else:
                pos = self._positions_get()

            if pos is None:
                code, msg = self._err()
                self.logger.warning(f"[History] positions_get returned None [{code}] {msg}")
                return self._empty_df()

            if len(pos) == 0:
                return self._empty_df()

            df = pd.DataFrame([p._asdict() for p in pos])

            # If both provided, verify symbol match (exactness)
            if ticket is not None and symbol:
                sym = str(symbol).strip()
                if "symbol" in df.columns:
                    if not (df["symbol"] == sym).any():
                        self.logger.error(
                            f"[History] Ticket {ticket} found but symbol mismatch. Expected={sym}, got={df['symbol'].unique().tolist()}"
                        )
                        return self._empty_df()

            return df

    def resolve_symbol_from_ticket(self, ticket: int) -> Optional[str]:
        """
        Convenience: if position is currently OPEN, resolve its symbol quickly by ticket.
        """
        df = self.positions_df(ticket=ticket)
        if df.empty or "symbol" not in df.columns:
            return None
        return str(df["symbol"].iloc[0])

    # -------------------------
    # DEALS HISTORY (date-range required)
    # -------------------------
    def deals_history_df(
        self,
        date_from: datetime,
        date_to: datetime,
        *,
        symbol: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Raw deals history. Uses symbol as MT5 group filter when provided.
        """
        with self.lock:
            if not self._ensure_connected():
                code, msg = self._err()
                self.logger.error(f"[History] MT5 not connected [{code}] {msg}")
                return self._empty_df()

            group = self._group(symbol)
            deals = self._history_deals_get(date_from, date_to, group=group)

            if deals is None:
                code, msg = self._err()
                self.logger.warning(f"[History] history_deals_get returned None [{code}] {msg}")
                return self._empty_df()

            if len(deals) == 0:
                return self._empty_df()

            df = pd.DataFrame([d._asdict() for d in deals])
            if "time" in df.columns:
                df.sort_values("time", inplace=True, ascending=True)
            return df

    def deals_df(
        self,
        date_from: datetime,
        date_to: datetime,
        *,
        symbol: Optional[str] = None,
        position_id: Optional[int] = None,
        order_ticket: Optional[int] = None,
        deal_ticket: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Deals filtered by (symbol as optimizer) + ticket filters (exactness).

        - symbol -> reduces pull (group filter)
        - position_id -> filters by position_id/position column
        - order_ticket -> filters by 'order' column (if present)
        - deal_ticket -> filters by 'ticket' column (deal ticket)
        """
        with self.lock:
            df = self.deals_history_df(date_from, date_to, symbol=symbol)
            if df.empty:
                return df

            # Apply ticket filters (AND logic)
            pos_col = self._pos_col(df)
            if position_id is not None:
                if not pos_col:
                    return self._empty_df()
                df = self._apply_int_filter(df, pos_col, position_id)

            if order_ticket is not None:
                df = self._apply_int_filter(df, "order", order_ticket)

            if deal_ticket is not None:
                df = self._apply_int_filter(df, "ticket", deal_ticket)

            return df

    # -------------------------
    # ORDERS HISTORY (date-range required)
    # -------------------------
    def orders_history_df(
        self,
        date_from: datetime,
        date_to: datetime,
        *,
        symbol: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Raw orders history. Uses symbol as MT5 group filter when provided.
        """
        with self.lock:
            if not self._ensure_connected():
                code, msg = self._err()
                self.logger.error(f"[History] MT5 not connected [{code}] {msg}")
                return self._empty_df()

            group = self._group(symbol)
            orders = self._history_orders_get(date_from, date_to, group=group)

            if orders is None:
                code, msg = self._err()
                self.logger.warning(f"[History] history_orders_get returned None [{code}] {msg}")
                return self._empty_df()

            if len(orders) == 0:
                return self._empty_df()

            df = pd.DataFrame([o._asdict() for o in orders])

            if "time_done" in df.columns:
                df.sort_values("time_done", inplace=True, ascending=True)
            elif "time_setup" in df.columns:
                df.sort_values("time_setup", inplace=True, ascending=True)

            return df

    def orders_df(
        self,
        date_from: datetime,
        date_to: datetime,
        *,
        symbol: Optional[str] = None,
        order_ticket: Optional[int] = None,
        position_id: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Orders filtered by (symbol as optimizer) + ticket filters (exactness).

        - symbol -> reduces pull (group filter)
        - order_ticket -> filters by 'ticket' (order ticket)
        - position_id -> filters by position_id/position if present
        """
        with self.lock:
            df = self.orders_history_df(date_from, date_to, symbol=symbol)
            if df.empty:
                return df

            # order ticket is usually 'ticket' in orders DF
            if order_ticket is not None:
                df = self._apply_int_filter(df, "ticket", order_ticket)

            # sometimes orders include position refs
            if position_id is not None:
                pos_col = self._pos_col(df)
                if pos_col:
                    df = self._apply_int_filter(df, pos_col, position_id)
                else:
                    # if not present, keep empty to be strict
                    return self._empty_df()

            return df

    # -------------------------
    # CLOSED TRADES SUMMARY (range required)
    # -------------------------
    def closed_trades_df(
        self,
        date_from: datetime,
        date_to: datetime,
        *,
        symbol: Optional[str] = None,
        position_id: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        One row per CLOSED trade (by position_id), computed from deals.

        Uses:
        - date range (required)
        - symbol as optimizer (group filter)
        - optional position_id to target exactly one trade
        """
        with self.lock:
            deals = self.deals_df(
                date_from,
                date_to,
                symbol=symbol,
                position_id=position_id,
            )
            if deals.empty:
                return self._empty_df()

            pos_col = self._pos_col(deals)
            if not pos_col:
                self.logger.warning("[History] Cannot summarize closed trades: no position_id/position column.")
                return self._empty_df()

            # Try to use MT5 entry flags to detect IN vs OUT
            has_entry = "entry" in deals.columns
            entry_in = getattr(mt5, "DEAL_ENTRY_IN", 0)
            entry_out = getattr(mt5, "DEAL_ENTRY_OUT", 1)

            rows = []
            for pid, g in deals.groupby(pos_col, dropna=False):
                if g.empty:
                    continue

                if "time" in g.columns:
                    g = g.sort_values("time", ascending=True)

                if has_entry:
                    g_in = g[g["entry"] == entry_in]
                    g_out = g[g["entry"] == entry_out]
                    # If there is no OUT, trade not closed within this window
                    if g_out.empty:
                        continue
                else:
                    # Without entry info we cannot reliably decide closed-ness
                    # So we skip (strict mode)
                    continue

                symbol_val = str(g["symbol"].iloc[0]) if "symbol" in g.columns else ""

                # side based on first IN deal type
                side = ""
                if "type" in g_in.columns and not g_in.empty:
                    t = int(g_in["type"].iloc[0])
                    if t == getattr(mt5, "DEAL_TYPE_BUY", 0):
                        side = "BUY"
                    elif t == getattr(mt5, "DEAL_TYPE_SELL", 1):
                        side = "SELL"
                    else:
                        side = str(t)

                # weighted prices
                def wavg(df_: pd.DataFrame) -> float:
                    if df_.empty or "price" not in df_.columns or "volume" not in df_.columns:
                        return 0.0
                    v = df_["volume"].astype(float)
                    p = df_["price"].astype(float)
                    tv = float(v.sum())
                    return float((p * v).sum() / tv) if tv > 0 else float(p.mean())

                open_price = wavg(g_in)
                close_price = wavg(g_out)

                open_time = int(g_in["time"].min()) if "time" in g_in.columns else None
                close_time = int(g_out["time"].max()) if "time" in g_out.columns else None

                volume = float(g_in["volume"].astype(float).sum()) if "volume" in g_in.columns else 0.0

                profit = float(g["profit"].fillna(0).astype(float).sum()) if "profit" in g.columns else 0.0
                swap = float(g["swap"].fillna(0).astype(float).sum()) if "swap" in g.columns else 0.0
                commission = float(g["commission"].fillna(0).astype(float).sum()) if "commission" in g.columns else 0.0
                total_pnl = profit + swap + commission

                rows.append(
                    {
                        "position_id": pid,
                        "symbol": symbol_val,
                        "side": side,
                        "open_time": open_time,
                        "close_time": close_time,
                        "open_price": float(open_price),
                        "close_price": float(close_price),
                        "volume": float(volume),
                        "profit": float(profit),
                        "swap": float(swap),
                        "commission": float(commission),
                        "total_pnl": float(total_pnl),
                        "deal_count": int(len(g)),
                    }
                )

            if not rows:
                return self._empty_df()

            out = pd.DataFrame(rows)
            if "close_time" in out.columns:
                out.sort_values("close_time", inplace=True, ascending=True)
            return out
