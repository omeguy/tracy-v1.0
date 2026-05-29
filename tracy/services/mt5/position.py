# services/mt5/position.py

import time
import datetime
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple, List, ClassVar

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None

from services.mt5.orders import OrderService


class PositionError(Exception):
    pass


def _require_mt5() -> None:
    if mt5 is None:
        raise PositionError("MetaTrader5 module not available (MT5 runtime is required for this operation)")


def _now() -> int:
    return int(time.time())


def _side01_to_str(side01: int) -> str:
    s = int(side01)
    if s == 0:
        return "BUY"
    if s == 1:
        return "SELL"
    raise PositionError(f"Invalid side01: {side01} (expected 0 or 1)")


def _close_side_str(side01: int) -> str:
    # If opened BUY(0) -> close with SELL, if opened SELL(1) -> close with BUY
    return "SELL" if int(side01) == 0 else "BUY"


@dataclass(slots=True)
class Position:
    """
    Smart Position object (MT5-realistic):

    - side01 is STRICT: 0=BUY, 1=SELL
    - OPEN/UPDATE snapshot comes from mt5.positions_get(ticket)
    - After close, positions_get(ticket) becomes empty; we finalize using mt5.history_deals_get
      filtered by position_id == ticket

    Persistence:
      - DB is source of truth via injected `db` dependency (expects upsert_position(dict))
      - Redis is COMPULSORY via injected `cache` dependency:
          if Redis write fails -> raise PositionError

    New:
      - DB event logging via db.insert_position_event(...) (best-effort, never blocks trading)
    """

    # ---- dependencies (inject like cache)
    logger: Any
    db: Any
    cache: Any              # must provide: cache_position_snapshot(...)
    orders: OrderService

    # ---- identity / context
    bot_name: str
    market: str

    # ---- order inputs
    symbol: str
    side01: int             # 0=BUY, 1=SELL (STRICT)
    volume: float

    mt5_lock: Optional[Any] = None

    deviation: int = 20
    magic: int = 0
    comment: str = "TRACY"
    sl: Optional[float] = None
    tp: Optional[float] = None
    external_id: str = ""

    # ---- runtime (filled by MT5)
    ticket: Optional[int] = None
    deal_open: Optional[int] = None
    deal_close: Optional[int] = None

    # ---- fields that match your DB schema
    type: Optional[int] = None
    price_open: Optional[float] = None
    price_current: Optional[float] = None
    profit: Optional[float] = None
    swap: Optional[float] = None

    time_open: Optional[int] = None
    time_update: Optional[int] = None

    close_time: Optional[int] = None
    close_price: Optional[float] = None
    commission: Optional[float] = None
    total_pnl: Optional[float] = None

    status: str = "new"  # new/open/closed/failed
    meta: Dict[str, Any] = field(default_factory=dict)

    _CLOSED_SEEN: ClassVar[Dict[int, int]] = {}
    _closed_seen_ttl_seconds: ClassVar[int] = 6 * 3600

    @staticmethod
    def _last_error_text() -> str:
        if mt5 is None:
            return "[MT5_MISSING] MetaTrader5 module not available"
        try:
            code, msg = mt5.last_error()
            return f"[{code}] {msg}"
        except Exception as e:
            return f"[last_error_exception:{e}]"

    @classmethod
    def _positions_get_safe(cls, *, logger: Any, ticket: Optional[int] = None, symbol: Optional[str] = None, lock: Optional[Any] = None):
        def call():
            if ticket is not None:
                return mt5.positions_get(ticket=int(ticket))
            if symbol:
                return mt5.positions_get(symbol=str(symbol).strip())
            return mt5.positions_get()

        try:
            if lock is not None:
                with lock:
                    return call()
            return call()
        except Exception as e:
            try:
                logger.error(f"[Position] positions_get exception: {e}")
            except Exception:
                pass
            return None

    @classmethod
    def _history_deals_get_safe(cls, *, logger: Any, date_from, date_to, lock: Optional[Any] = None):
        def call():
            return mt5.history_deals_get(date_from, date_to)

        try:
            if lock is not None:
                with lock:
                    return call()
            return call()
        except Exception as e:
            try:
                logger.error(f"[Position] history_deals_get exception: {e}")
            except Exception:
                pass
            return None


    # -------------------------
    # Events (DB) - best-effort
    # -------------------------
    def _emit_event(
        self,
        *,
        event_type: str,
        reason: Optional[str] = None,
        mt5_retcode: Optional[int] = None,
        mt5_retmsg: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Best-effort event logging.
        Never raises (we don't want event logging to break trading / cleanup).
        """
        fn = getattr(self.db, "insert_position_event", None)
        if fn is None:
            return

        try:
            fn(
                event_type=str(event_type),
                reason=str(reason) if reason else None,
                ticket=int(self.ticket) if self.ticket is not None else None,
                symbol=str(self.symbol).upper() if self.symbol else None,
                mt5_retcode=int(mt5_retcode) if mt5_retcode is not None else None,
                mt5_retmsg=str(mt5_retmsg)[:255] if mt5_retmsg else None,
                payload=json.dumps(payload, default=str) if payload is not None else None,
            )
        except Exception as e:
            # best-effort only
            try:
                self.logger.warning(f"[Position] event log failed (ignored): {e}")
            except Exception:
                pass

    # -------------------------
    # Redis helpers
    # -------------------------
    def _redis_key(self) -> str:
        if self.ticket is None:
            return f"unknown:{_now()}"
        return str(int(self.ticket))

    # -------------------------
    # DB payload (matches DBManager schema)
    # -------------------------
    def _db_payload(self) -> Dict[str, Any]:
        if self.ticket is None:
            raise PositionError("No ticket set yet")

        side_str = str(int(self.side01))
        type_int = int(self.type) if self.type is not None else int(self.side01)

        return {
            "ticket": int(self.ticket),

            "symbol": self.symbol,
            "side": side_str,
            "type": type_int,

            "volume": float(self.volume),
            "price_open": self.price_open,
            "price_current": self.price_current,

            "sl": 0.0 if self.sl is None else float(self.sl),
            "tp": 0.0 if self.tp is None else float(self.tp),

            "magic": int(self.magic),
            "comment": self.comment,
            "external_id": self.external_id or "",

            "time_open": self.time_open,
            "time_update": self.time_update,

            "profit": self.profit,
            "swap": self.swap,

            "status": self.status,

            "close_time": self.close_time,
            "close_price": self.close_price,
            "commission": self.commission,
            "total_pnl": self.total_pnl,
        }

    def _persist_db_and_redis(self, raw: Optional[Dict[str, Any]] = None) -> None:
        # DB
        try:
            self.db.upsert_position(self._db_payload())
        except Exception as e:
            raise PositionError(f"DB upsert_position failed: {e}")

        # Redis is compulsory; write a standardized envelope.
        try:
            self.cache.cache_position_snapshot(
                self._redis_key(),
                status=self.status,
                data=self.to_dict(),
                raw=raw,
                symbol=self.symbol,
            )
        except Exception as e:
            raise PositionError(f"Redis persist failed (COMPULSORY): {e}")

    # -------------------------
    # MT5 data capture
    # -------------------------
    def refresh_from_mt5_position(self) -> Optional[Tuple[Any, Dict[str, Any]]]:
        _require_mt5()

        if self.ticket is None:
            raise PositionError("refresh_from_mt5_position needs a ticket")

        pos = self._positions_get_safe(logger=self.logger, ticket=int(self.ticket), lock=self.mt5_lock)
        if pos is None or len(pos) == 0:
            return None

        p = pos[0]
        d = p._asdict() if hasattr(p, "_asdict") else {}

        self.type = int(d.get("type", int(self.side01)))
        self.volume = float(d.get("volume", self.volume))

        if d.get("price_open") is not None:
            self.price_open = float(d["price_open"])
        if d.get("price_current") is not None:
            self.price_current = float(d["price_current"])

        if d.get("profit") is not None:
            self.profit = float(d["profit"])
        if d.get("swap") is not None:
            self.swap = float(d["swap"])

        if d.get("time") is not None:
            self.time_open = int(d["time"])
        if d.get("time_update") is not None:
            self.time_update = int(d["time_update"])

        if d.get("comment") is not None:
            self.comment = str(d["comment"])
        if d.get("external_id") is not None:
            self.external_id = str(d["external_id"] or "")

        return p, d

    def _history_deals_for_position(self, *, lookback_minutes: int = 180) -> List[Dict[str, Any]]:
        _require_mt5()

        if self.ticket is None:
            raise PositionError("history needs a ticket")

        dt_to = datetime.datetime.now()
        dt_from = dt_to - datetime.timedelta(minutes=int(lookback_minutes))

        deals = self._history_deals_get_safe(logger=self.logger, date_from=dt_from, date_to=dt_to, lock=self.mt5_lock)
        if deals is None:
            return []

        out: List[Dict[str, Any]] = []
        for deal in deals:
            dd = deal._asdict() if hasattr(deal, "_asdict") else {}
            try:
                if int(dd.get("position_id", -1)) == int(self.ticket):
                    out.append(dd)
            except Exception:
                continue
        return out

    def finalize_from_history(self) -> Dict[str, Any]:
        deals = self._history_deals_for_position(lookback_minutes=180)
        if not deals:
            return {"ok": False, "error": "no_history_deals_for_position"}

        open_deal = None
        close_deal = None
        for d in deals:
            entry = int(d.get("entry", -1))
            if entry == 0 and open_deal is None:
                open_deal = d
            elif entry == 1 and close_deal is None:
                close_deal = d

        if close_deal is None:
            close_deal = sorted(deals, key=lambda x: int(x.get("time", 0)))[-1]

        # side/type reflect the open side, not the close side.
        if open_deal is not None and open_deal.get("type") is not None:
            try:
                opened_type = int(open_deal.get("type"))
                self.type = opened_type
                self.side01 = opened_type
            except Exception:
                pass

        total_commission = 0.0
        total_pnl = 0.0
        for d in deals:
            commission = float(d.get("commission", 0.0) or 0.0)
            swap = float(d.get("swap", 0.0) or 0.0)
            profit = float(d.get("profit", 0.0) or 0.0)
            fee = float(d.get("fee", 0.0) or 0.0)

            total_commission += commission
            total_pnl += (profit + swap + commission + fee)

        self.close_time = int(close_deal.get("time", _now()))
        if close_deal.get("price") is not None:
            self.close_price = float(close_deal.get("price") or 0.0)

        self.commission = total_commission
        self.total_pnl = total_pnl
        self.status = "closed"

        return {
            "ok": True,
            "open_deal": open_deal,
            "close_deal": close_deal,
            "all_deals": deals,
            "total_commission": total_commission,
            "total_pnl": total_pnl,
        }

    # -------------------------
    # OPEN trade
    # -------------------------
    def market_order(self) -> Dict[str, Any]:
        side_str = _side01_to_str(self.side01)

        self._emit_event(
            event_type="OPEN_ATTEMPT",
            reason="market_order",
            payload={
                "symbol": self.symbol,
                "side": side_str,
                "volume": float(self.volume),
                "magic": int(self.magic),
                "comment": self.comment,
            },
        )

        self.logger.info(
            f"[Position] market_order side01={self.side01}({side_str}) {self.symbol} vol={self.volume}"
        )

        res = self.orders.market_order(
            symbol=self.symbol,
            side=side_str,
            volume=float(self.volume),
            deviation=int(self.deviation),
            magic=int(self.magic),
            comment=self.comment,
            sl=self.sl,
            tp=self.tp,
        )

        if not res.get("ok"):
            self.status = "failed"
            self._emit_event(
                event_type="OPEN_FAIL",
                reason="market_order_failed",
                mt5_retcode=res.get("retcode"),
                mt5_retmsg=res.get("comment"),
                payload={"result": res},
            )
            return res

        self.ticket = int(res.get("order"))
        self.deal_open = res.get("deal")

        # Discover actual position ticket, not order ticket.
        ticket = self._discover_ticket_after_deal(symbol=self.symbol, magic=int(self.magic))
        if ticket is None:
            # fallback: keep order as ticket only if we have no choice (still better than crashing)
            self.ticket = int(res.get("order"))
        else:
            self.ticket = int(ticket)


        snap = self.refresh_from_mt5_position()
        self.status = "open"
        if snap is None:
            self.time_update = _now()

        self._persist_db_and_redis(raw=res)

        self._emit_event(
            event_type="OPEN_SUCCESS",
            reason="market_order",
            mt5_retcode=res.get("retcode"),
            mt5_retmsg=res.get("comment"),
            payload={"ticket": self.ticket, "deal_open": self.deal_open},
        )

        return res

    # -------------------------
    # UPDATE snapshot while open
    # -------------------------
    def snapshot_update(self) -> Dict[str, Any]:
        snap = self.refresh_from_mt5_position()
        if snap is None:
            return {"ok": False, "error": "position_not_open"}

        self.status = "open"
        self._persist_db_and_redis(raw={"positions_get": snap[1]})
        return {"ok": True, "positions_get": snap[1]}

    # -------------------------
    # CLOSE trade (partial close aware)
    # -------------------------
    def close(self, *, volume: float) -> Dict[str, Any]:
        if self.ticket is None:
            raise PositionError("close called with no ticket")

        close_side = _close_side_str(self.side01)

        self._emit_event(
            event_type="CLOSE_ATTEMPT",
            reason="position_close",
            payload={
                "ticket": int(self.ticket),
                "symbol": self.symbol,
                "close_side": close_side,
                "volume": float(volume),
                "magic": int(self.magic),
            },
        )

        self.logger.info(f"[Position] close ticket={self.ticket} close_side={close_side} vol={volume}")

        res = self.orders.close_position(
            position_ticket=int(self.ticket),
            symbol=self.symbol,
            side=close_side,
            volume=float(volume),
            deviation=int(self.deviation),
            magic=int(self.magic),
            comment="TRACY_CLOSE",
        )

        if not res.get("ok"):
            self._emit_event(
                event_type="CLOSE_FAIL",
                reason="close_order_send_failed",
                mt5_retcode=res.get("retcode"),
                mt5_retmsg=res.get("comment"),
                payload={"result": res},
            )
            return res

        self.deal_close = res.get("deal")

        # If still open, this is a partial close.
        snap = self.refresh_from_mt5_position()
        if snap is not None:
            self.status = "open"
            if self.time_update is None:
                self.time_update = _now()
            self._persist_db_and_redis(raw={"close_order_send": res, "positions_get": snap[1], "partial": True})

            self._emit_event(
                event_type="CLOSE_PARTIAL",
                reason="position_still_open_after_close",
                mt5_retcode=res.get("retcode"),
                mt5_retmsg=res.get("comment"),
                payload={"close_order_send": res, "positions_get": snap[1]},
            )

            return {"ok": True, "partial": True, "close_order_send": res, "positions_get": snap[1]}

        # fully closed -> finalize history
        hist = self.finalize_from_history()
        self._persist_db_and_redis(raw={"close_order_send": res, "history": hist, "partial": False})

        self._emit_event(
            event_type="CLOSE_SUCCESS",
            reason="position_closed",
            mt5_retcode=res.get("retcode"),
            mt5_retmsg=res.get("comment"),
            payload={"close_order_send": res, "history_ok": bool(hist.get("ok"))},
        )

        return {"ok": True, "partial": False, "close_order_send": res, "history": hist}

    # -------------------------
    # Serialize
    # -------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "bot_name": self.bot_name,
            "market": self.market,
            "symbol": self.symbol,

            "side01": int(self.side01),
            "type": int(self.type) if self.type is not None else None,

            "ticket": self.ticket,
            "deal_open": self.deal_open,
            "deal_close": self.deal_close,

            "volume": float(self.volume),
            "price_open": self.price_open,
            "price_current": self.price_current,

            "sl": self.sl,
            "tp": self.tp,

            "magic": int(self.magic),
            "comment": self.comment,
            "external_id": self.external_id,

            "time_open": self.time_open,
            "time_update": self.time_update,

            "profit": self.profit,
            "swap": self.swap,

            "close_time": self.close_time,
            "close_price": self.close_price,
            "commission": self.commission,
            "total_pnl": self.total_pnl,

            "status": self.status,
            "meta": self.meta,
        }

    # =====================================================
    # BOT-LEVEL MONITOR
    # =====================================================
    @classmethod
    def monitor_open_positions(
        cls,
        *,
        logger: Any,
        dbm: Any,
        cache: Any,
        bot_name: str,
        market: str,
        poll_seconds: int = 5,
        history_lookback_hours: int = 2,
        limit: int = 5000,
        stop_event: Optional[Any] = None,
        magic: Optional[int] = None,
        magics: Optional[list[int]] = None,
        symbol: Optional[str] = None,
        mt5_lock: Optional[Any] = None,
    ) -> None:
        _require_mt5()

        def should_stop() -> bool:
            if stop_event is None:
                return False
            try:
                return bool(stop_event.is_set())
            except Exception:
                return False

        logger.info(
            f"[Position] monitor_open_positions started bot={bot_name} poll={poll_seconds}s"
            + (f" symbol={str(symbol).upper()}" if symbol else "")
            + (f" magic={int(magic)}" if magic is not None else "")
            + (f" magics={[int(m) for m in magics]}" if magics else "")
        )

        while not should_stop():
            try:
                tickets = dbm.fetch_open_tickets(
                    limit=int(limit),
                    symbol=(str(symbol).upper() if symbol else None),
                    magic=magic,
                    magics=magics,
                )
                if tickets:
                    logger.debug(f"[Position] open tickets ({len(tickets)}): {tickets[:10]}")

                for ticket in tickets:
                    cls._refresh_one_ticket(
                        logger=logger,
                        dbm=dbm,
                        cache=cache,
                        ticket=int(ticket),
                        bot_name=bot_name,
                        market=market,
                        history_lookback_hours=int(history_lookback_hours),
                        mt5_lock=mt5_lock,
                    )

            except Exception as e:
                logger.error(f"[Position] monitor loop error: {e}")

            time.sleep(int(poll_seconds))

    @classmethod
    def _refresh_one_ticket(
        cls,
        *,
        logger: Any,
        dbm: Any,
        cache: Any,
        ticket: int,
        bot_name: str,
        market: str,
        history_lookback_hours: int,
        mt5_lock: Optional[Any] = None,
    ) -> None:
        _require_mt5()

        pos = cls._positions_get_safe(logger=logger, ticket=int(ticket), lock=mt5_lock)

        if pos is None:
            logger.warning(f"[Position] positions_get returned None ticket={ticket} last_error={cls._last_error_text()}")
            return

        if len(pos) == 0:
            now_ts = int(time.time())
            last_seen = cls._CLOSED_SEEN.get(int(ticket))
            if last_seen is not None and (now_ts - int(last_seen)) < int(cls._closed_seen_ttl_seconds):
                return

            closed = cls._mark_closed_from_history(
                logger=logger,
                dbm=dbm,
                cache=cache,
                ticket=int(ticket),
                bot_name=bot_name,
                market=market,
                history_lookback_hours=int(history_lookback_hours),
                mt5_lock=mt5_lock,
            )
            if closed:
                cls._CLOSED_SEEN[int(ticket)] = now_ts
                logger.info(f"[Position] ticket={ticket} marked CLOSED from history")
            return

        p = pos[0]
        d = p._asdict() if hasattr(p, "_asdict") else {}

        payload = {
            "ticket": int(d.get("ticket", ticket)),
            "symbol": str(d.get("symbol", "")),
            "side": str(int(d.get("type", 0))),
            "type": int(d.get("type", 0)),

            "volume": float(d.get("volume", 0.0) or 0.0),
            "price_open": float(d.get("price_open", 0.0) or 0.0),
            "price_current": float(d.get("price_current", 0.0) or 0.0),

            "sl": float(d.get("sl", 0.0) or 0.0),
            "tp": float(d.get("tp", 0.0) or 0.0),

            "magic": int(d.get("magic", 0) or 0),
            "comment": str(d.get("comment", "") or ""),
            "external_id": str(d.get("external_id", "") or ""),

            "time_open": int(d.get("time", 0) or 0),
            "time_update": int(d.get("time_update", 0) or 0),

            "profit": float(d.get("profit", 0.0) or 0.0),
            "swap": float(d.get("swap", 0.0) or 0.0),

            "status": "open",

            "close_time": None,
            "close_price": None,
            "commission": None,
            "total_pnl": None,
        }

        dbm.upsert_position(payload)

        data = {
            "bot_name": bot_name,
            "market": market,
            "symbol": payload["symbol"],

            "side01": int(payload["type"]),
            "type": int(payload["type"]),

            "ticket": int(payload["ticket"]),
            "deal_open": None,
            "deal_close": None,

            "volume": float(payload["volume"]),
            "price_open": payload["price_open"],
            "price_current": payload["price_current"],

            "sl": payload["sl"],
            "tp": payload["tp"],

            "magic": int(payload["magic"]),
            "comment": payload["comment"],
            "external_id": payload["external_id"],

            "time_open": payload["time_open"],
            "time_update": payload["time_update"],

            "profit": payload["profit"],
            "swap": payload["swap"],

            "close_time": None,
            "close_price": None,
            "commission": None,
            "total_pnl": None,

            "status": "open",
            "meta": {"source": "monitor"},
        }

        cache.cache_position_snapshot(
            str(payload["ticket"]),
            status="open",
            data=data,
            raw={"positions_get": d},
            symbol=payload["symbol"],
        )

    @classmethod
    def _mark_closed_from_history(
        cls,
        *,
        logger: Any,
        dbm: Any,
        cache: Any,
        ticket: int,
        bot_name: str,
        market: str,
        history_lookback_hours: int,
        mt5_lock: Optional[Any] = None,
    ) -> bool:
        _require_mt5()

        dt_to = datetime.datetime.now()
        dt_from = dt_to - datetime.timedelta(hours=int(history_lookback_hours))

        deals = cls._history_deals_get_safe(logger=logger, date_from=dt_from, date_to=dt_to, lock=mt5_lock)
        if deals is None:
            logger.warning(f"[Position] history_deals_get None ticket={ticket} last_error={cls._last_error_text()}")
            return False

        pos_deals: List[Dict[str, Any]] = []
        for deal in deals:
            try:
                if int(getattr(deal, "position_id", -1)) == int(ticket):
                    dd = deal._asdict() if hasattr(deal, "_asdict") else {}
                    pos_deals.append(dd)
            except Exception:
                continue

        if not pos_deals:
            return False

        open_deal = None
        close_deal = None
        for d in pos_deals:
            entry = int(d.get("entry", -1))
            if entry == 0 and open_deal is None:
                open_deal = d
            elif entry == 1 and close_deal is None:
                close_deal = d

        if close_deal is None:
            close_deal = sorted(pos_deals, key=lambda x: int(x.get("time", 0)))[-1]

        opened_type = int(open_deal.get("type", 0)) if open_deal else 0

        total_commission = 0.0
        total_pnl = 0.0
        profit_sum = 0.0
        swap_sum = 0.0

        for d in pos_deals:
            commission = float(d.get("commission", 0.0) or 0.0)
            swap = float(d.get("swap", 0.0) or 0.0)
            profit = float(d.get("profit", 0.0) or 0.0)
            fee = float(d.get("fee", 0.0) or 0.0)

            total_commission += commission
            profit_sum += profit
            swap_sum += swap
            total_pnl += (profit + swap + commission + fee)

        close_symbol = str(close_deal.get("symbol", "") or "").upper()

        close_payload = {
            "symbol": close_symbol,
            "side": str(opened_type),
            "type": int(opened_type),

            "close_time": int(close_deal.get("time", int(time.time()))),
            "close_price": float(close_deal.get("price", 0.0) or 0.0),

            "commission": float(total_commission),
            "total_pnl": float(total_pnl),

            "profit": float(profit_sum),
            "swap": float(swap_sum),
        }

        dbm.mark_position_closed(int(ticket), close_payload)

        # Event: monitor marked closed.
        try:
            fn = getattr(dbm, "insert_position_event", None)
            if fn is not None:
                fn(
                    event_type="MONITOR_MARK_CLOSED",
                    reason="positions_get_empty",
                    ticket=int(ticket),
                    symbol=close_symbol,
                    payload=json.dumps(
                        {"open_deal": open_deal, "close_deal": close_deal},
                        default=str
                    )
                )
        except Exception:
            pass

        data = {
            "bot_name": bot_name,
            "market": market,
            "symbol": close_symbol,

            "side01": int(opened_type),
            "type": int(opened_type),

            "ticket": int(ticket),
            "deal_open": None,
            "deal_close": None,

            "volume": None,
            "price_open": None,
            "price_current": None,

            "sl": None,
            "tp": None,

            "magic": None,
            "comment": None,
            "external_id": None,

            "time_open": None,
            "time_update": None,

            "profit": close_payload["profit"],
            "swap": close_payload["swap"],

            "close_time": close_payload["close_time"],
            "close_price": close_payload["close_price"],
            "commission": close_payload["commission"],
            "total_pnl": close_payload["total_pnl"],

            "status": "closed",
            "meta": {"source": "monitor"},
        }

        cache.cache_position_snapshot(
            str(ticket),
            status="closed",
            data=data,
            raw={"history_deals": pos_deals, "open_deal": open_deal, "close_deal": close_deal},
            symbol=close_symbol,
        )

        try:
            cache.remove_open_ticket(str(ticket), symbol=close_symbol)
        except Exception:
            pass

        return True
    
    def _discover_ticket_after_deal(self, *, symbol: str, magic: int, lookback_seconds: int = 10) -> Optional[int]:
        _require_mt5()

        since = int(time.time()) - int(lookback_seconds)
        pos = self._positions_get_safe(logger=self.logger, symbol=str(symbol).strip(), lock=self.mt5_lock)
        if not pos:
            return None

        # pick most recent matching magic
        best = None
        best_time = -1
        for p in pos:
            d = p._asdict() if hasattr(p, "_asdict") else {}
            try:
                if int(d.get("magic", 0) or 0) != int(magic):
                    continue
                t = int(d.get("time", 0) or 0)
                if t >= since and t > best_time:
                    best_time = t
                    best = d
            except Exception:
                continue

        if best and best.get("ticket"):
            return int(best["ticket"])
        return None

    # -------------------------
    # MODIFY SL/TP (uses OrdersService)
    # -------------------------
    def modify_sl_tp(self, *, sl: Optional[float] = None, tp: Optional[float] = None) -> Dict[str, Any]:
        """
        Modify SL/TP on MT5, then persist updated snapshot to DB + Redis.

        Rules:
        - If MT5 modify fails -> do NOT update DB/Redis
        - If MT5 modify succeeds -> refresh snapshot and persist
        """
        if self.ticket is None:
            raise PositionError("modify_sl_tp called with no ticket")

        self._emit_event(
            event_type="SLTP_ATTEMPT",
            reason="position_modify_sl_tp",
            payload={"ticket": int(self.ticket), "sl": sl, "tp": tp, "magic": int(self.magic)},
        )

        res = self.orders.modify_sl_tp(
            position_ticket=int(self.ticket),
            symbol=str(self.symbol),
            sl=sl,
            tp=tp,
            magic=int(self.magic),
            comment="TRACY_SLTP",
        )

        if not res.get("ok"):
            self._emit_event(
                event_type="SLTP_FAIL",
                reason="orders.modify_sl_tp_failed",
                mt5_retcode=res.get("retcode"),
                mt5_retmsg=res.get("comment"),
                payload={"result": res},
            )
            return res

        # Update local fields (best-effort)
        if sl is not None:
            self.sl = float(sl)
        if tp is not None:
            self.tp = float(tp)

        # Refresh from MT5 to capture real position state, then persist
        snap = self.refresh_from_mt5_position()
        if snap is None:
            # position might have closed between modify and refresh
            # We can still persist what we know, or finalize from history if you want
            self.status = "open"
            self._persist_db_and_redis(raw={"modify_sl_tp": res, "positions_get": None})
        else:
            self.status = "open"
            self._persist_db_and_redis(raw={"modify_sl_tp": res, "positions_get": snap[1]})

        self._emit_event(
            event_type="SLTP_SUCCESS",
            reason="position_modify_sl_tp",
            mt5_retcode=res.get("retcode"),
            mt5_retmsg=res.get("comment"),
            payload={"ticket": int(self.ticket), "sl": sl, "tp": tp},
        )

        return res
