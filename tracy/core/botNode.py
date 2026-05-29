# core/botNode.py

import time
import json
import traceback
from typing import Optional, Dict, Any, List
from enum import Enum

from services.mt5.position import Position, PositionError
from services.mt5.orders import OrderService


class BotCriticalError(Exception):
    """Raised when a bot experiences a critical failure that requires
       a full engine shutdown."""
    pass


class BotRunMode(str, Enum):
    TRADING = "trading"
    MANAGE_ONLY = "manage_only"   # positions only, NO step()
    SLEEP = "sleep"               # do nothing (no maintenance, no step), just wait
    WARMUP = "warmup"             # one cycle maintenance-only, then TRADING


class BotNode:
    """
    Base class for all bot strategy nodes.

    Responsibilities:
      - Runs the loop
      - Calls child's step()
      - Best-effort cleanup on crash
      - Raises BotCriticalError for the engine to catch
      - Supports loop_interval override
      - Redis cache is compulsory (cache injected by engine)
      - Optional per-bot redis heartbeat + tick counter
      - Position monitoring + Redis index reconciliation (DB-backed)
      - One system stop strategy:
            - stop loop (self.stop)
            - cancel all bot-owned pending orders (symbol + magic)
            - close all bot-owned positions (symbol + magic)
            - let child do cleanup (stop_strategy)
    """

    def __init__(self, *, mt5, config, magic: Optional[int] = None, notifier, db, logger, market, symbol, cache, bot_params: Optional[Dict[str, Any]] = None):
        self.mt5 = mt5
        self.config = config
        self.notifier = notifier
        self.db = db
        self.logger = logger
        # Dynamic strategy parameters from BOT_PARAMS_JSON.
        # Individual strategy classes can read any agreed key from self.bot_params.
        self.bot_params = dict(bot_params or {})
        self.cache = cache  # Compulsory dependency.

        self.market = str(market).lower().strip()
        self.symbol = str(symbol).strip()
        self.bot_name = str(config.app.bot_name).lower()

        self.magic = int(magic) if magic is not None else int(self.bot_params.get("magic", 0) or 0)
        self.deviation = int(self.bot_params.get("deviation", 10) or 10)

        self.loop_interval = 1
        self.running = True

        self._crashed: bool = False          # True only for real failures / panic
        self._exit_reason: Optional[str] = None

        self._stop_started = False
        self._system_stop_done = False
        self._system_stop_reason: Optional[str] = None

        # Cache the OrderService we use to avoid recreating locks in stop paths.
        self._orders_svc: Optional[OrderService] = None

        self._last_redis_hb = 0.0
        self._redis_hb_interval = max(5, int(getattr(self.cache.cfg, "hb_ttl", 60) / 2))

        self._last_pos_monitor = 0.0
        self._pos_monitor_interval = 60

        self._last_pos_rebuild = 0.0
        self._pos_rebuild_interval = 20 * 60

        self._pos_limit = 5000
        self._pos_history_lookback_hours = 2

        # Run mode and warmup state. Default is one warmup cycle before trading.
        self.mode: BotRunMode = BotRunMode.WARMUP
        self._warmup_cycles_left: int = 1  # "wait one cycle and trade"

        # Sleep behavior.
        self._sleep_interval_sec: int = 30

        self.logger.info(
            f"[{self.__class__.__name__}] Initialized "
            f"(market={self.market}, symbol={self.symbol}, bot={self.bot_name}, magic={self.magic}, dev={self.deviation}, mode={self.mode.value})"
        )

        # Unique id for redis keys (prefer bot_key if engine provided it)
        self.bot_key = str(getattr(self, "bot_key", "") or "").strip()
        if not self.bot_key:
            # fallback unique tag
            self.bot_key = f"{self.market}:{self.symbol}:{int(self.magic)}"

        # safe key tag (avoid colons/spaces in redis key segments)
        self._redis_tag = self.bot_key.replace(" ", "_").replace(":", "_").upper()

        self._pos_open_symbol = f"{self.symbol}__{self._redis_tag}"

    # ------------------------------------------------------------------
    # CHILD MUST IMPLEMENT THIS
    # ------------------------------------------------------------------
    def step(self):
        raise NotImplementedError()

    # ------------------------------------------------------------------
    # OPTIONAL: child-defined cleanup hook (runs AFTER system stop)
    # ------------------------------------------------------------------
    def stop_strategy(self):
        pass

    # ------------------------------------------------------------------
    # Normalize enums/strings into "trading", "sleep", etc.
    # ------------------------------------------------------------------
    def _norm(self, x) -> str:
        if x is None:
            return ""
        try:
            v = getattr(x, "value", None)
            if isinstance(v, str) and v:
                return v.strip().lower()
        except Exception:
            pass

        s = str(x).strip()
        if "." in s:
            s = s.rsplit(".", 1)[-1]
        return s.strip().lower()

    def set_mode(self, mode: BotRunMode, *, reason: str = "") -> None:
        # Accept:
        # - BotRunMode enum
        # - strings like "trading", "warmup"
        # - accidental "BotRunMode.TRADING" strings
        if isinstance(mode, BotRunMode):
            new_mode = mode
        else:
            s = str(mode).strip()
            if s.startswith("BotRunMode."):
                s = s.split(".", 1)[1]
            s = s.lower()
            new_mode = BotRunMode(s)

        if self.mode == new_mode:
            return

        old = self.mode
        self.mode = new_mode

        if reason:
            self.logger.info(f"[{self.__class__.__name__}] mode {old.value} -> {new_mode.value} reason={reason}")
        else:
            self.logger.info(f"[{self.__class__.__name__}] mode {old.value} -> {new_mode.value}")

    # ------------------------------------------------------------------
    # PUBLIC STOP SIGNAL
    # ------------------------------------------------------------------
    def stop(self, *, reason: str = ""):
        if self._stop_started:
            return
        self._stop_started = True
        self.running = False
        if reason:
            self.logger.warning(f"[{self.__class__.__name__}] stop() called reason={reason}")
        else:
            self.logger.warning(f"[{self.__class__.__name__}] stop() called")

    def soft_stop(self, *, reason: str = ""):
        """
        Stop bot loop WITHOUT canceling orders or closing positions.
        Used for normal shutdowns / policy stop when close_behavior=KEEP_OPEN.
        """
        if self._exit_reason is None and reason:
            self._exit_reason = reason
        self.stop(reason=reason or "soft_stop")

    def reset_runtime_state(self) -> None:
        """
        Reset loop-only state before this bot object is restarted in the same process.
        Config, market, symbol, magic, DB, cache, notifier, and MT5 references stay unchanged.
        """
        self.running = True
        self._crashed = False
        self._exit_reason = None
        self._stop_started = False
        self._system_stop_done = False
        self._system_stop_reason = None
        self.mode = BotRunMode.WARMUP
        self._warmup_cycles_left = 1

    def magic_for(self, slot: int = 0) -> int:
        """
        Derive a strategy-owned magic from this bot's engine-assigned magic.

        The engine/orchestrator assigns one base magic per bot. Strategies use
        slots for their internal legs so different bots never overlap:
          base=361, slot=0 -> 36100
          base=361, slot=1 -> 36101
          base=362, slot=0 -> 36200
        """
        base = int(self.magic)
        slot = int(slot)
        if base <= 0:
            raise ValueError("bot magic must be greater than 0")
        if slot < 0 or slot > 99:
            raise ValueError("magic slot must be between 0 and 99")
        return (base * 100) + slot

    def owned_magic_slots(self) -> List[int]:
        """
        Magic slots this bot owns.
        Single-leg strategies can use the default slot 0.
        Multi-leg strategies should override this and return their slot list.
        """
        return [0]

    def owned_magics(self) -> List[int]:
        """
        Magic numbers this bot owns for cleanup.
        Prefer overriding owned_magic_slots() instead of duplicating magic math.
        """
        return [self.magic_for(slot) for slot in self.owned_magic_slots()]

    # ------------------------------------------------------------------
    # NODE ENGINE -> BOT MODE SYNC
    # ------------------------------------------------------------------
    def _sync_mode_from_node_engine(self) -> None:
        node = getattr(self, "node_engine", None)
        if not node:
            return

        d = getattr(node, "last_decision", None)
        if not d:
            return

        mode = getattr(d, "mode", None)
        if mode is None:
            return

        # Normalize enum/string forms before applying policy decisions.
        mode_str = self._norm(mode)

        if mode_str == "panic":
            self._crashed = True
            self.system_stop(reason="policy_panic")
            raise BotCriticalError("Policy PANIC")

        if mode_str == "stop":
            close_behavior = getattr(d, "close_behavior", None)
            cb = self._norm(close_behavior)

            if cb == "close_all":
                if self._exit_reason is None:
                    self._exit_reason = str(getattr(d, "reason", "") or "policy_stop_close_all")
                self.system_stop(reason=str(getattr(d, "reason", "") or "policy_stop_close_all"))
                return

            self.soft_stop(reason=str(getattr(d, "reason", "") or "policy_stop"))
            return

        if mode_str == "sleep":
            ss = getattr(d, "sleep_seconds", None)
            try:
                if ss is not None:
                    self._sleep_interval_sec = max(1, int(ss))
            except Exception:
                pass

            if self.mode != BotRunMode.SLEEP:
                self.set_mode(BotRunMode.SLEEP, reason=str(getattr(d, "reason", "") or "policy_sleep"))
            return

        if mode_str == "manage_only":
            if self.mode != BotRunMode.MANAGE_ONLY:
                self.set_mode(BotRunMode.MANAGE_ONLY, reason=str(getattr(d, "reason", "") or "policy_manage_only"))
            return

        if mode_str == "trading":
            entering = False
            try:
                fn = getattr(node, "entering_trading", None)
                if callable(fn):
                    entering = bool(fn())
            except Exception:
                entering = False

            if entering and self.mode != BotRunMode.WARMUP:
                self._warmup_cycles_left = max(1, int(getattr(self, "_warmup_cycles_left", 1) or 1))
                self.set_mode(BotRunMode.WARMUP, reason="enter_trading_warmup")
                return

            if self.mode != BotRunMode.TRADING:
                self.set_mode(BotRunMode.TRADING, reason=str(getattr(d, "reason", "") or "policy_trading"))
            return

    # ------------------------------------------------------------------
    # REDIS: per-bot heartbeat + tick counter
    # ------------------------------------------------------------------
    def _redis_tick(self):
        self.cache.incr_stat(f"{self._redis_tag}:tick")

        now = time.time()
        if (now - self._last_redis_hb) >= self._redis_hb_interval:
            hb_key = self.cache.key("bot", self._redis_tag, "hb")
            payload = {
                "bot": self.bot_name,
                "symbol": self.symbol,
                "market": self.market,
                "status": "running",
                "ts": int(now),
            }
            self.cache.set_json(hb_key, payload, ttl=int(self.cache.cfg.hb_ttl))
            self._last_redis_hb = now

    def _redis_sleep_heartbeat(self):
        """
        During SLEEP we still want the bot to appear alive in Redis
        (heartbeat only). No tick increments, no maintenance.
        """
        now = time.time()
        if (now - self._last_redis_hb) >= self._redis_hb_interval:
            hb_key = self.cache.key("bot", self._redis_tag, "hb")
            payload = {
                "bot": self.bot_name,
                "symbol": self.symbol,
                "market": self.market,
                "status": "sleeping",
                "ts": int(now),
            }
            self.cache.set_json(hb_key, payload, ttl=int(self.cache.cfg.hb_ttl))
            self._last_redis_hb = now

    # ------------------------------------------------------------------
    # POSITIONS: Redis-first monitoring + DB reconciliation
    # ------------------------------------------------------------------
    def _should_run_pos_monitor(self) -> bool:
        return (time.time() - self._last_pos_monitor) >= float(self._pos_monitor_interval)

    def _should_run_pos_rebuild(self) -> bool:
        return (time.time() - self._last_pos_rebuild) >= float(self._pos_rebuild_interval)

    def _maintenance_tick(self):
        now = time.time()

        if self._should_run_pos_rebuild():
            self.rebuild_open_positions_index()
            self._last_pos_rebuild = now

        if self._should_run_pos_monitor():
            self.position_monitor()
            self._last_pos_monitor = now

    def rebuild_open_positions_index(self):
        # Keep the Redis open-ticket set scoped to this bot's owned magics.
        # Multiple bots may trade the same symbol, so symbol-only DB reads are not enough.
        db_tickets = set(
            self.db.fetch_open_tickets(
                limit=int(self._pos_limit),
                symbol=self.symbol,
                magics=self.owned_magics(),
            ) or []
        )
        rd_tickets = set(self.cache.get_open_tickets(symbol=self._pos_open_symbol, limit=int(self._pos_limit)) or [])

        missing = db_tickets - rd_tickets
        stale = rd_tickets - db_tickets

        for t in missing:
            self.cache.add_open_ticket(str(int(t)), symbol=self._pos_open_symbol)

        for t in stale:
            self.cache.remove_open_ticket(str(int(t)), symbol=self._pos_open_symbol)

        if missing or stale:
            self.logger.info(
                f"[{self.__class__.__name__}] rebuilt pos_open index "
                f"symbol={self.symbol} (added={len(missing)}, removed={len(stale)})"
            )

    def position_monitor(self):
        tickets = self.cache.get_open_tickets(symbol=self._pos_open_symbol, limit=int(self._pos_limit)) or []
        if not tickets:
            tickets = self.db.fetch_open_tickets(
                limit=int(self._pos_limit),
                symbol=self.symbol,
                magics=self.owned_magics(),
            ) or []

        if not tickets:
            return

        for t in tickets:
            Position._refresh_one_ticket(
                logger=self.logger,
                dbm=self.db,
                cache=self.cache,
                ticket=int(t),
                bot_name=self.bot_name,
                market=self.market,
                history_lookback_hours=int(self._pos_history_lookback_hours),
                mt5_lock=getattr(self.mt5, "mt5_lock", None) or getattr(self.mt5, "_lock", None),
            )

    # ------------------------------------------------------------------
    # SYSTEM STOP STRATEGY
    # ------------------------------------------------------------------
    def _get_orders_service(self):
        if self._orders_svc is not None:
            return self._orders_svc

        for attr in ("orders", "order_service"):
            svc = getattr(self.mt5, attr, None)
            if svc is not None:
                self._orders_svc = svc
                return svc

        # Use MT5Service's lock when available so order operations cannot race
        # against engine-level connect/disconnect calls.
        shared_lock = getattr(self.mt5, "mt5_lock", None) or getattr(self.mt5, "_lock", None)
        if shared_lock is not None:
            self._orders_svc = OrderService(logger=self.logger, lock=shared_lock)
        else:
            self._orders_svc = OrderService(logger=self.logger)
        return self._orders_svc

    def _fetch_mt5_positions(self):
        try:
            return self.mt5.positions_get(symbol=self.symbol)
        except TypeError:
            return self.mt5.positions_get()
        except Exception:
            return None

    def _emit_event(self, event_type: str, *, reason: str = "", payload: Optional[Dict[str, Any]] = None):
        try:
            fn = getattr(self.db, "insert_position_event", None)
            if fn is None:
                return
            fn(
                event_type=event_type,
                reason=reason or None,
                ticket=None,
                symbol=self.symbol,
                payload=(json.dumps(payload, default=str) if payload else None),
            )
        except Exception as e:
            self.logger.warning(f"[{self.__class__.__name__}] event log failed (ignored): {e}")

    # --- everything below here stays EXACTLY as you pasted it ---
    # (cancel pending, close positions, system_stop, run loop, etc.)

    def _cancel_owned_pending_orders(self) -> dict:
        owned_magics = [int(m) for m in self.owned_magics() if int(m) != 0]
        if not owned_magics:
            self.logger.warning(
                f"[{self.__class__.__name__}] system_stop: no owned magics "
                f"(refusing pending-order cancel). Set BOT_PARAMS_JSON magic."
            )
            return {"ok": False, "error": "no_owned_magics", "canceled": 0, "failed": 0, "results": []}

        orders = self._get_orders_service()

        cancel_fn = getattr(orders, "cancel_pending_orders", None)
        if cancel_fn is None:
            self.logger.error(
                f"[{self.__class__.__name__}] system_stop: OrderService.cancel_pending_orders missing. "
                f"Update services/mt5/orders.py first."
            )
            return {"ok": False, "error": "cancel_pending_orders_missing", "canceled": 0, "failed": 0, "results": []}

        def upsert_order_row(row: Dict[str, Any]):
            try:
                fn = getattr(self.db, "upsert_order", None)
                if fn is None:
                    return
                fn(row)
            except Exception as e:
                self.logger.warning(f"[{self.__class__.__name__}] cancel_pending: upsert_order failed (ignored): {e}")

        def mark_canceled(order_ticket: int, *, reason: str, retcode=None, retmsg=None, cancel_time: Optional[int] = None):
            try:
                fn = getattr(self.db, "mark_order_canceled", None)
                if fn is None:
                    return
                fn(
                    order_ticket=int(order_ticket),
                    cancel_time=int(cancel_time or time.time()),
                    cancel_reason=reason,
                    mt5_retcode=retcode,
                    mt5_retmsg=retmsg,
                )
            except Exception as e:
                self.logger.warning(f"[{self.__class__.__name__}] cancel_pending: mark_order_canceled failed (ignored): {e}")

        self._emit_event(
            "CANCEL_PENDING_ATTEMPT",
            reason="system_stop",
            payload={"symbol": self.symbol, "magics": owned_magics, "bot": self.bot_name},
        )

        try:
            combined_results = []
            canceled = 0
            failed = 0

            for magic in owned_magics:
                out_one = cancel_fn(
                    symbol=self.symbol,
                    magic=int(magic),
                    comment=f"{self.bot_name}_SYS_CANCEL",
                )
                combined_results.extend(out_one.get("results") or [])
                canceled += int(out_one.get("canceled") or 0)
                failed += int(out_one.get("failed") or 0)

            out = {
                "ok": failed == 0,
                "canceled": canceled,
                "failed": failed,
                "results": combined_results,
            }

            results = out.get("results") or []

            now_ts = int(time.time())

            for r in results:
                ok = bool(r.get("ok"))
                retcode = r.get("retcode")
                retmsg = r.get("comment") or r.get("retmsg") or r.get("message")

                snap = r.get("order_snapshot") or {}
                order_ticket = snap.get("ticket") or r.get("order_ticket") or r.get("ticket")
                if not order_ticket:
                    continue

                row = {
                    "order_ticket": int(order_ticket),
                    "symbol": str(snap.get("symbol") or r.get("symbol") or self.symbol).upper(),
                    "magic": int(snap.get("magic") or r.get("magic") or self.magic),

                    "type": snap.get("type"),
                    "state": snap.get("state"),

                    "time_setup": snap.get("time_setup"),
                    "time_done": snap.get("time_done"),

                    "volume_initial": snap.get("volume_initial"),
                    "volume_current": snap.get("volume_current"),

                    "price_open": snap.get("price_open"),
                    "sl": snap.get("sl"),
                    "tp": snap.get("tp"),

                    "comment": snap.get("comment") or "",
                    "status": "canceled" if ok else "pending",

                    "cancel_time": now_ts if ok else None,
                    "cancel_reason": "system_stop" if ok else None,
                    "mt5_retcode": retcode,
                    "mt5_retmsg": retmsg,
                }

                upsert_order_row(row)

                if ok:
                    mark_canceled(
                        int(order_ticket),
                        reason="system_stop",
                        retcode=retcode,
                        retmsg=retmsg,
                        cancel_time=now_ts,
                    )

            self._emit_event(
                "CANCEL_PENDING_DONE",
                reason="system_stop",
                payload={"ok": bool(out.get("ok")), "canceled": canceled, "failed": failed},
            )

            self.logger.warning(
                f"[{self.__class__.__name__}] system_stop cancel_pending: ok={out.get('ok')} "
                f"canceled={canceled} failed={failed}"
            )
            return out

        except Exception as e:
            self.logger.error(f"[{self.__class__.__name__}] system_stop cancel_pending exception: {e}")
            self.logger.debug(traceback.format_exc())

            self._emit_event(
                "CANCEL_PENDING_EXCEPTION",
                reason="system_stop",
                payload={"error": str(e), "symbol": self.symbol, "magic": int(self.magic)},
            )

            return {"ok": False, "error": f"exception:{e}", "canceled": 0, "failed": 0, "results": []}

    def _close_owned_positions_with_position_tool(self) -> dict:
        owned_magics = {int(m) for m in self.owned_magics() if int(m) != 0}
        if not owned_magics:
            self.logger.warning(
                f"[{self.__class__.__name__}] system_stop: no owned magics "
                f"(refusing mass-close). Set BOT_PARAMS_JSON magic."
            )
            return {"ok": False, "error": "no_owned_magics"}

        positions = self._fetch_mt5_positions()
        if positions is None:
            try:
                code, msg = self.mt5.last_error()
                self.logger.warning(f"[{self.__class__.__name__}] system_stop: positions_get None last_error=[{code}] {msg}")
            except Exception:
                self.logger.warning(f"[{self.__class__.__name__}] system_stop: positions_get None")
            return {"ok": False, "error": "positions_get_none"}

        owned: List[Dict[str, Any]] = []
        for p in positions:
            d = p._asdict() if hasattr(p, "_asdict") else {}
            try:
                sym = str(d.get("symbol", "") or "").upper()
                mg = int(d.get("magic", 0) or 0)
                if sym == self.symbol and mg in owned_magics:
                    owned.append(d)
            except Exception:
                continue

        if not owned:
            self.logger.info(
                f"[{self.__class__.__name__}] system_stop: no owned positions "
                f"(symbol={self.symbol}, magics={sorted(owned_magics)})"
            )
            return {"ok": True, "closed": 0, "failed": 0}

        self.logger.warning(
            f"[{self.__class__.__name__}] system_stop: closing {len(owned)} owned position(s) "
            f"(symbol={self.symbol}, magics={sorted(owned_magics)})"
        )

        orders = self._get_orders_service()

        closed = 0
        failed = 0
        results = []

        for d in owned:
            ticket = int(d.get("ticket", 0) or 0)
            vol = float(d.get("volume", 0.0) or 0.0)
            side01 = int(d.get("type", 0) or 0)
            pos_magic = int(d.get("magic", self.magic) or self.magic)

            if not ticket or vol <= 0:
                failed += 1
                results.append({"ticket": ticket, "ok": False, "error": "bad_ticket_or_volume"})
                continue

            try:
                pos = Position(
                    logger=self.logger,
                    db=self.db,
                    cache=self.cache,
                    orders=orders,
                    bot_name=self.bot_name,
                    market=self.market,
                    symbol=self.symbol,
                    side01=side01,
                    volume=vol,
                    mt5_lock=getattr(self.mt5, "mt5_lock", None) or getattr(self.mt5, "_lock", None),
                    deviation=int(self.deviation),
                    magic=int(pos_magic),
                    comment=f"{self.bot_name}_SYS_STOP",
                )
                pos.ticket = ticket

                res = pos.close(volume=vol)
                results.append({"ticket": ticket, **res})

                if res.get("ok"):
                    try:
                        self.cache.remove_open_ticket(str(ticket), symbol=self._pos_open_symbol)
                    except Exception:
                        pass
                    closed += 1
                else:
                    failed += 1

            except PositionError as pe:
                failed += 1
                results.append({"ticket": ticket, "ok": False, "error": str(pe)})
            except Exception as e:
                failed += 1
                results.append({"ticket": ticket, "ok": False, "error": f"exception:{e}"})

        return {"ok": failed == 0, "closed": closed, "failed": failed, "results": results}

    def system_stop(self, *, reason: str):
        if self._system_stop_done:
            return
        self._system_stop_done = True

        if self._system_stop_reason is None:
            self._system_stop_reason = str(reason or "unknown")
        root_reason = self._system_stop_reason

        self.logger.warning(f"[{self.__class__.__name__}] SYSTEM STOP triggered reason={root_reason}")

        self._emit_event("SYSTEM_STOP_START", reason="system_stop", payload={
            "reason": root_reason,
            "symbol": self.symbol,
            "magic": int(self.magic),
            "bot": self.bot_name,
            "market": self.market,
        })

        self.stop(reason=root_reason)

        out_cancel = None
        try:
            out_cancel = self._cancel_owned_pending_orders()
            self.logger.warning(
                f"[{self.__class__.__name__}] system_stop cancel_pending result: ok={out_cancel.get('ok')} "
                f"canceled={out_cancel.get('canceled')} failed={out_cancel.get('failed')}"
            )
        except Exception as e:
            self.logger.error(f"[{self.__class__.__name__}] system_stop cancel_pending failed: {e}")
            self.logger.debug(traceback.format_exc())
            self._emit_event("SYSTEM_STOP_CANCEL_PENDING_EXCEPTION", reason="system_stop", payload={"error": str(e)})

        out_close = None
        try:
            out_close = self._close_owned_positions_with_position_tool()
            self.logger.warning(
                f"[{self.__class__.__name__}] system_stop close result: ok={out_close.get('ok')} "
                f"closed={out_close.get('closed')} failed={out_close.get('failed')}"
            )
        except Exception as e:
            self.logger.error(f"[{self.__class__.__name__}] system_stop close failed: {e}")
            self.logger.debug(traceback.format_exc())
            self._emit_event("SYSTEM_STOP_CLOSE_POSITIONS_EXCEPTION", reason="system_stop", payload={"error": str(e)})

        try:
            self.stop_strategy()
        except Exception as e:
            self.logger.error(f"[{self.__class__.__name__}] stop_strategy() failed: {e}")
            self._emit_event("SYSTEM_STOP_CHILD_CLEANUP_EXCEPTION", reason="system_stop", payload={"error": str(e)})

        self._emit_event("SYSTEM_STOP_DONE", reason="system_stop", payload={
            "reason": root_reason,
            "cancel": {
                "ok": (out_cancel or {}).get("ok"),
                "canceled": (out_cancel or {}).get("canceled"),
                "failed": (out_cancel or {}).get("failed"),
            },
            "close": {
                "ok": (out_close or {}).get("ok"),
                "closed": (out_close or {}).get("closed"),
                "failed": (out_close or {}).get("failed"),
            }
        })

    # ------------------------------------------------------------------
    # MAIN LOOP + CRASH HANDLING
    # ------------------------------------------------------------------
    def run(self, *, stop_event):
        self.logger.info(f"[{self.__class__.__name__}] run() started")

        try:
            while not stop_event.is_set() and self.running:

                # keep bot mode aligned with node engine decision (if present)
                try:
                    self._sync_mode_from_node_engine()
                except BotCriticalError:
                    raise
                except Exception as e:
                    self.logger.error(f"[{self.__class__.__name__}] node_engine sync error: {e}")

                if self.mode == BotRunMode.SLEEP:
                    try:
                        self._redis_sleep_heartbeat()
                    except Exception as re:
                        self.logger.error(f"[{self.__class__.__name__}] Redis failure (compulsory): {re}")
                        self.logger.debug(traceback.format_exc())
                        self._crashed = True
                        self.system_stop(reason=f"redis_failure:{re}")
                        raise BotCriticalError(f"Redis failure: {re}")

                    wait_s = int(self._sleep_interval_sec)
                    try:
                        node = getattr(self, "node_engine", None)
                        fn = getattr(node, "sleep_seconds_remaining", None) if node else None
                        if callable(fn):
                            wait_s = max(1, int(fn()))
                    except Exception:
                        pass
                    stop_event.wait(max(1, wait_s))

                    continue

                try:
                    self._redis_tick()
                except Exception as re:
                    self.logger.error(f"[{self.__class__.__name__}] Redis failure (compulsory): {re}")
                    self.logger.debug(traceback.format_exc())
                    self._crashed = True
                    self.system_stop(reason=f"redis_failure:{re}")
                    raise BotCriticalError(f"Redis failure: {re}")

                try:
                    self._maintenance_tick()
                except Exception as pe:
                    self.logger.error(f"[{self.__class__.__name__}] Position maintenance failure (compulsory): {pe}")
                    self.logger.debug(traceback.format_exc())
                    self._crashed = True
                    self.system_stop(reason=f"position_maintenance_failure:{pe}")
                    raise BotCriticalError(f"Position maintenance failure: {pe}")

                # Friday pre-close cleanup (once/day): cancel pending orders only.
                try:
                    # permission switch (default False if bot didn't define it)
                    if bool(getattr(self, "enable_friday_preclose", False)):

                        node = getattr(self, "node_engine", None)
                        if node and node.should_run_friday_preclose_once(threshold_minutes=16):
                            self.logger.warning(
                                f"[{self.__class__.__name__}] Friday pre-close trigger: cancel pending orders "
                                f"(symbol={self.symbol}, owned_magics={self.owned_magics()})"
                            )

                            out = self._cancel_owned_pending_orders()

                            if bool((out or {}).get("ok")):
                                try:
                                    node.mark_friday_preclose_done()
                                except Exception:
                                    pass

                except Exception as e:
                    self.logger.error(f"[{self.__class__.__name__}] Friday pre-close hook error: {e}")

                if self.mode == BotRunMode.WARMUP:
                    self._warmup_cycles_left -= 1
                    if self._warmup_cycles_left <= 0:
                        self.mode = BotRunMode.TRADING
                        self.logger.info(f"[{self.__class__.__name__}] warmup done -> TRADING")
                    time.sleep(int(getattr(self, "loop_interval", 1)))
                    continue

                if self.mode == BotRunMode.MANAGE_ONLY:
                    time.sleep(int(getattr(self, "loop_interval", 1)))
                    continue

                try:
                    self.step()

                except BotCriticalError:
                    self._crashed = True
                    self.system_stop(reason="bot_critical_error")
                    raise

                except Exception as e:
                    self.logger.error(f"[{self.__class__.__name__}] CRITICAL FAILURE: {e}")
                    self.logger.debug(traceback.format_exc())
                    self._crashed = True
                    self.system_stop(reason=f"exception:{e}")
                    raise BotCriticalError(str(e))

                time.sleep(int(getattr(self, "loop_interval", 1)))

        except BotCriticalError:
            raise

        except Exception as e:
            self.logger.error(f"[{self.__class__.__name__}] fatal run() error: {e}")
            self.logger.debug(traceback.format_exc())

        finally:
            # Only do a full system_stop (cancel+close) if we actually crashed/panicked.
            if self._crashed:
                try:
                    self.system_stop(reason=self._exit_reason or "crash_cleanup")
                except Exception:
                    pass
            else:
                # Normal shutdown: just stop loop, keep positions.
                try:
                    self.soft_stop(reason=self._exit_reason or "normal_shutdown")
                except Exception:
                    pass
