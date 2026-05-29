from dataclasses import dataclass, field
from typing import Any, Dict, Optional, List
import threading
import re

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None


@dataclass(slots=True)
class OrderService:
    """
    MT5 Order executor.

    Rules:
    - Does NOT call mt5.initialize() or mt5.login()
    - Assumes MT5 is already connected
    - Thread-safe via lock (MT5 API is process-wide)
    """

    logger: Any
    lock: threading.RLock = field(default_factory=threading.RLock)

    def _require_mt5(self) -> bool:
        if mt5 is None:
            self.logger.error("[Orders] MetaTrader5 module not available (MT5 runtime is required for this operation)")
            return False
        return True

    # -------------------------
    # helpers
    # -------------------------
    def _err(self) -> str:
        if mt5 is None:
            return "[MT5_MISSING] MetaTrader5 module not available"
        try:
            code, msg = mt5.last_error()
            return f"[{code}] {msg}"
        except Exception as e:
            return f"[last_error_exception:{e}]"

    def _fail(self, error: str, **extra) -> Dict[str, Any]:
        """
        Stable failure envelope for order operations.
        Keeps downstream DB/log code from branching on missing keys.
        """
        out = {
            "ok": False,
            "error": str(error),
            "retcode": None,
            "comment": None,
            "request_id": None,
            "order": None,
            "deal": None,
            "volume": None,
            "price": None,
            "bid": None,
            "ask": None,
            "raw": None,
        }
        out.update(extra)
        return out

    def _safe_comment(self, comment: str, *, fallback: str = "TRACY") -> str:
        """
        MT5 comments are broker-sensitive. Keep them short, ASCII, and free of
        separators/spaces that some servers reject.
        """
        raw = str(comment or fallback).strip()
        safe = re.sub(r"[^A-Za-z0-9]+", "", raw)
        return (safe or fallback)[:20]

    def _ensure_connected(self) -> bool:
        if mt5 is None:
            return False
        try:
            return mt5.account_info() is not None
        except Exception:
            return False

    def ensure_symbol(self, symbol: str) -> bool:
        """
        Ensure symbol exists and is visible in MarketWatch.
        """
        if not symbol or not symbol.strip():
            self.logger.error("[Orders] ensure_symbol: empty symbol")
            return False

        if not self._require_mt5():
            return False

        symbol = symbol.strip()

        try:
            info = mt5.symbol_info(symbol)
        except Exception as e:
            self.logger.error(f"[Orders] symbol_info({symbol}) exception: {e}")
            return False

        if info is None:
            self.logger.error(f"[Orders] Symbol not found: {symbol}. {self._err()}")
            return False

        if not info.visible:
            try:
                selected = mt5.symbol_select(symbol, True)
            except Exception as e:
                self.logger.error(f"[Orders] symbol_select({symbol}) exception: {e}")
                return False

            if not selected:
                self.logger.error(f"[Orders] symbol_select({symbol}) failed. {self._err()}")
                return False

        return True

    def _normalize_volume(self, symbol: str, volume: float) -> float:
        """
        Align volume to symbol's lot step/min/max.
        """
        if mt5 is None:
            return float(volume)

        try:
            info = mt5.symbol_info(symbol)
        except Exception:
            return float(volume)

        if info is None:
            return float(volume)

        vmin = float(getattr(info, "volume_min", 0.01))
        vmax = float(getattr(info, "volume_max", volume))
        vstep = float(getattr(info, "volume_step", 0.01))

        v = max(vmin, min(vmax, float(volume)))

        steps = round((v - vmin) / vstep) if vstep > 0 else 0
        v2 = vmin + steps * vstep

        return float(round(v2, 6))

    def _tick_price(self, symbol: str, side: str) -> Optional[float]:
        if mt5 is None:
            self.logger.error("[Orders] _tick_price called but MetaTrader5 module not available")
            return None
        try:
            t = mt5.symbol_info_tick(symbol)
        except Exception as e:
            self.logger.error(f"[Orders] symbol_info_tick({symbol}) exception: {e}")
            return None

        if t is None:
            self.logger.error(f"[Orders] symbol_info_tick({symbol}) returned None. {self._err()}")
            return None
        return float(t.ask) if side.upper() == "BUY" else float(t.bid)

    def _positions_get_ticket(self, ticket: int):
        try:
            return mt5.positions_get(ticket=int(ticket))
        except Exception as e:
            self.logger.error(f"[Orders] positions_get(ticket={ticket}) exception: {e}")
            return None

    def _orders_get(self, *, symbol: Optional[str] = None):
        try:
            if symbol:
                return mt5.orders_get(symbol=str(symbol))
            return mt5.orders_get()
        except Exception as e:
            self.logger.error(f"[Orders] orders_get exception: {e}")
            return None

    def _result_to_dict(self, result) -> Dict[str, Any]:
        """
        Always returns stable keys so downstream logging/DB does not crash.
        """
        if result is None:
            return self._fail("order_send_returned_none")

        d = result._asdict() if hasattr(result, "_asdict") else {}
        retcode = d.get("retcode")

        ok = False
        if mt5 is not None:
            ok = retcode in (mt5.TRADE_RETCODE_DONE, getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", -1))

        return {
            "ok": ok,
            "error": None if ok else "trade_rejected",
            "retcode": retcode,
            "comment": d.get("comment"),
            "request_id": d.get("request_id"),
            "order": d.get("order"),
            "deal": d.get("deal"),
            "volume": d.get("volume"),
            "price": d.get("price"),
            "bid": d.get("bid"),
            "ask": d.get("ask"),
            "raw": d,
        }

    def _send_order(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute mt5.order_send and always return the standard result envelope.
        """
        try:
            result = mt5.order_send(request)
            return self._result_to_dict(result)
        except Exception as e:
            self.logger.error(f"[Orders] order_send exception: {e}")
            return self._fail("order_send_exception", comment=str(e))

    def _order_to_dict(self, o) -> Dict[str, Any]:
        """
        Convert an mt5 order object to a safe dict.
        """
        d = o._asdict() if hasattr(o, "_asdict") else {}
        return {
            "ticket": d.get("ticket"),
            "time_setup": d.get("time_setup"),
            "time_done": d.get("time_done"),
            "type": d.get("type"),
            "state": d.get("state"),
            "symbol": d.get("symbol"),
            "magic": d.get("magic"),
            "volume_initial": d.get("volume_initial"),
            "volume_current": d.get("volume_current"),
            "price_open": d.get("price_open"),
            "sl": d.get("sl"),
            "tp": d.get("tp"),
            "comment": d.get("comment"),
            "raw": d,
        }

    # -------------------------
    # public api
    # -------------------------
    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        volume: float,
        deviation: int = 20,
        magic: int = 0,
        comment: str = "TRACY",
        sl: Optional[float] = None,
        tp: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Place a market BUY/SELL.
        """
        if not self._require_mt5():
            return self._fail("mt5_not_available")

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return self._fail("not_connected")

            symbol = symbol.strip()
            side = side.upper().strip()

            if side not in ("BUY", "SELL"):
                return self._fail("invalid_side", detail="side must be BUY or SELL")

            if not self.ensure_symbol(symbol):
                return self._fail("symbol_not_ready")

            volume_n = self._normalize_volume(symbol, volume)
            price = self._tick_price(symbol, side)
            if price is None:
                return self._fail("no_tick")

            order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": volume_n,
                "type": order_type,
                "price": price,
                "deviation": int(deviation),
                "magic": int(magic),
                "comment": self._safe_comment(comment),
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }

            if sl is not None:
                request["sl"] = float(sl)
            if tp is not None:
                request["tp"] = float(tp)

            out = self._send_order(request)

            if not out["ok"]:
                self.logger.error(
                    f"[Orders] market_order failed: {out.get('retcode')} {out.get('comment')} {self._err()}"
                )
            else:
                self.logger.info(
                    f"[Orders] market_order OK: order={out.get('order')} deal={out.get('deal')} vol={volume_n}"
                )

            return out

    def close_position(
        self,
        *,
        position_ticket: int,
        symbol: str,
        side: str,  # DEAL to send NOW: BUY or SELL
        volume: float,
        deviation: int = 20,
        magic: int = 0,
        comment: str = "TRACY_CLOSE",
    ) -> Dict[str, Any]:
        """
        Close an open position by sending a market deal.
        """
        if not self._require_mt5():
            return self._fail("mt5_not_available")

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return self._fail("not_connected")

            symbol = symbol.strip()
            side = side.upper().strip()

            if side not in ("BUY", "SELL"):
                return self._fail("invalid_side")

            if not self.ensure_symbol(symbol):
                return self._fail("symbol_not_ready")

            volume_n = self._normalize_volume(symbol, volume)

            order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
            price = self._tick_price(symbol, side)
            if price is None:
                return self._fail("no_tick")

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "position": int(position_ticket),
                "volume": volume_n,
                "type": order_type,
                "price": price,
                "deviation": int(deviation),
                "magic": int(magic),
                "comment": self._safe_comment(comment, fallback="TRACY_CLOSE"),
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }

            out = self._send_order(request)

            if not out["ok"]:
                self.logger.error(
                    f"[Orders] close_position failed: {out.get('retcode')} {out.get('comment')} {self._err()}"
                )
            else:
                self.logger.info(f"[Orders] close_position OK: position={position_ticket} deal={out.get('deal')}")

            return out

    def modify_sl_tp(
        self,
        *,
        position_ticket: int,
        symbol: str,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        magic: int = 0,
        comment: str = "TRACY_SLTP",
    ) -> Dict[str, Any]:
        """
        Modify SL/TP for an existing position.
        """
        if not self._require_mt5():
            return self._fail("mt5_not_available")

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return self._fail("not_connected")

            symbol = symbol.strip()
            if not self.ensure_symbol(symbol):
                return self._fail("symbol_not_ready")

            request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "symbol": symbol,
                "position": int(position_ticket),
                "magic": int(magic),
                "comment": self._safe_comment(comment, fallback="TRACY_SLTP"),
            }
            if sl is not None:
                request["sl"] = float(sl)
            if tp is not None:
                request["tp"] = float(tp)

            out = self._send_order(request)

            if not out["ok"]:
                self.logger.error(
                    f"[Orders] modify_sl_tp failed: {out.get('retcode')} {out.get('comment')} {self._err()}"
                )
            else:
                self.logger.info(f"[Orders] modify_sl_tp OK: position={position_ticket}")

            return out

    def partial_close_position(
        self,
        *,
        position_ticket: int,
        symbol: str,
        side: str,           # OPEN side: BUY or SELL
        close_volume: float,
        deviation: int = 20,
        magic: int = 0,
        comment: str = "TRACY_PARTIAL_CLOSE",
    ) -> Dict[str, Any]:
        """
        Partially close an open position by ticket.
        """
        if not self._require_mt5():
            return self._fail("mt5_not_available")

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return self._fail("not_connected")

            symbol = symbol.strip()
            side = side.upper().strip()

            if side not in ("BUY", "SELL"):
                return self._fail("invalid_side")

            if not self.ensure_symbol(symbol):
                return self._fail("symbol_not_ready")

            pos = self._positions_get_ticket(int(position_ticket))
            if not pos or len(pos) == 0:
                self.logger.error(f"[Orders] Position not found: {position_ticket}. {self._err()}")
                return self._fail("position_not_found")

            p = pos[0]
            p_symbol = str(getattr(p, "symbol", "")).strip()
            p_volume = float(getattr(p, "volume", 0.0))

            if p_symbol and p_symbol != symbol:
                self.logger.error(
                    f"[Orders] Ticket-symbol mismatch: ticket={position_ticket} pos_symbol={p_symbol} != given_symbol={symbol}"
                )
                return self._fail("ticket_symbol_mismatch")

            if p_volume <= 0:
                return self._fail("position_volume_zero")

            close_vol_n = self._normalize_volume(symbol, close_volume)

            if close_vol_n <= 0:
                return self._fail("invalid_close_volume")

            if close_vol_n > p_volume:
                self.logger.error(f"[Orders] close_volume too large: requested={close_vol_n} > open={p_volume}")
                return {
                    **self._fail("close_volume_exceeds_open"),
                    "open_volume": p_volume,
                    "requested_close": close_vol_n,
                }

            close_type = mt5.ORDER_TYPE_SELL if side == "BUY" else mt5.ORDER_TYPE_BUY
            close_side = "SELL" if side == "BUY" else "BUY"

            price = self._tick_price(symbol, close_side)
            if price is None:
                return self._fail("no_tick")

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "position": int(position_ticket),
                "volume": close_vol_n,
                "type": close_type,
                "price": price,
                "deviation": int(deviation),
                "magic": int(magic),
                "comment": self._safe_comment(comment, fallback="TRACY_PARTIAL_CLOSE"),
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }

            out = self._send_order(request)

            if not out["ok"]:
                self.logger.error(
                    f"[Orders] partial_close failed: {out.get('retcode')} {out.get('comment')} {self._err()}"
                )
            else:
                self.logger.info(
                    f"[Orders] partial_close OK: position={position_ticket} closed_vol={close_vol_n} remaining~={p_volume-close_vol_n}"
                )

            out["position_ticket"] = position_ticket
            out["closed_volume"] = close_vol_n
            out["open_volume_before"] = p_volume

            return out

    # -------------------------
    # pending orders
    # -------------------------
    def list_pending_orders(
        self,
        *,
        symbol: Optional[str] = None,
        magic: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Fetch pending orders from MT5 (live truth).
        """
        if not self._require_mt5():
            return {"ok": False, "error": "mt5_not_available", "orders": []}

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return {"ok": False, "error": "not_connected", "orders": []}

            if symbol is not None:
                symbol = symbol.strip()
                if not self.ensure_symbol(symbol):
                    return {"ok": False, "error": "symbol_not_ready", "orders": []}
                raw = self._orders_get(symbol=symbol)
            else:
                raw = self._orders_get()

            if raw is None:
                self.logger.error(f"[Orders] orders_get returned None. {self._err()}")
                return {"ok": False, "error": "orders_get_none", "orders": []}

            orders: List[Dict[str, Any]] = []
            for o in raw:
                od = self._order_to_dict(o)
                if magic is not None and int(od.get("magic") or 0) != int(magic):
                    continue
                orders.append(od)

            return {"ok": True, "orders": orders}

    def cancel_order(
        self,
        *,
        order_ticket: int,
        symbol: Optional[str] = None,
        comment: str = "TRACY_CANCEL",
    ) -> Dict[str, Any]:
        """
        Cancel (remove) a pending order by ticket.
        """
        if not self._require_mt5():
            return self._fail("mt5_not_available")

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return self._fail("not_connected")

            ticket = int(order_ticket)

            if symbol is None:
                raw = self._orders_get()
                if raw is None:
                    self.logger.error(f"[Orders] orders_get returned None while discovering symbol. {self._err()}")
                    return self._fail("orders_get_none")

                found_symbol = None
                found_order = None
                for o in raw:
                    t = int(getattr(o, "ticket", 0) or 0)
                    if t == ticket:
                        found_symbol = str(getattr(o, "symbol", "")).strip() or None
                        found_order = o
                        break

                if found_symbol is None:
                    return self._fail("order_not_found")
                symbol = found_symbol

                # snapshot for traceability (best-effort)
                snap = self._order_to_dict(found_order) if found_order is not None else None
            else:
                snap = None

            symbol = symbol.strip()
            if not self.ensure_symbol(symbol):
                return self._fail("symbol_not_ready")

            request = {
                "action": mt5.TRADE_ACTION_REMOVE,
                "order": ticket,
                "symbol": symbol,
                "comment": self._safe_comment(comment, fallback="TRACY_CANCEL"),
            }

            out = self._send_order(request)

            if not out["ok"]:
                self.logger.error(
                    f"[Orders] cancel_order failed: ticket={ticket} {out.get('retcode')} {out.get('comment')} {self._err()}"
                )
            else:
                self.logger.info(f"[Orders] cancel_order OK: ticket={ticket}")

            out["order_ticket"] = ticket
            out["symbol"] = symbol
            if snap is not None:
                out["order_snapshot"] = snap
            return out

    def cancel_pending_orders(
        self,
        *,
        symbol: str,
        magic: int,
        comment: str = "TRACY_CANCEL",
    ) -> Dict[str, Any]:
        """
        Cancel ALL pending orders for:
        - this symbol
        - and this magic

        Returns summary:
        - ok, canceled, failed, results[]
        results items include `order_snapshot` for DB traceability.
        """
        if not self._require_mt5():
            return {"ok": False, "error": "mt5_not_available", "canceled": 0, "failed": 0, "results": []}

        with self.lock:
            if not self._ensure_connected():
                self.logger.error(f"[Orders] MT5 not connected. {self._err()}")
                return {"ok": False, "error": "not_connected", "canceled": 0, "failed": 0, "results": []}

            symbol = symbol.strip()
            if not self.ensure_symbol(symbol):
                return {"ok": False, "error": "symbol_not_ready", "canceled": 0, "failed": 0, "results": []}

            raw = self._orders_get(symbol=symbol)
            if raw is None:
                self.logger.error(f"[Orders] orders_get({symbol}) returned None. {self._err()}")
                return {"ok": False, "error": "orders_get_none", "canceled": 0, "failed": 0, "results": []}

            results: List[Dict[str, Any]] = []
            canceled = 0
            failed = 0

            for o in raw:
                o_ticket = int(getattr(o, "ticket", 0) or 0)
                o_magic = int(getattr(o, "magic", 0) or 0)

                if o_magic != int(magic):
                    continue

                # Snapshot before cancel; this is DB truth even if cancel fails.
                snap = self._order_to_dict(o)

                req = {
                    "action": mt5.TRADE_ACTION_REMOVE,
                    "order": o_ticket,
                    "symbol": symbol,
                    "comment": self._safe_comment(comment, fallback="TRACY_CANCEL"),
                }

                out = self._send_order(req)

                # enrich for downstream DB writes
                out["order_ticket"] = o_ticket
                out["symbol"] = symbol
                out["magic"] = o_magic
                out["order_snapshot"] = snap

                results.append(out)

                if out["ok"]:
                    canceled += 1
                else:
                    failed += 1
                    self.logger.error(
                        f"[Orders] cancel_pending failed: ticket={o_ticket} ret={out.get('retcode')} "
                        f"{out.get('comment')} {self._err()}"
                    )

            return {
                "ok": (failed == 0),
                "canceled": canceled,
                "failed": failed,
                "results": results,
            }
