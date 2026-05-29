# core/engine/engine.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Any, Optional, Set
import time
import traceback
import json
from threading import RLock, Thread

from core.thread_manager import ThreadManager, ThreadSpec
from core.botNode import BotCriticalError, BotRunMode

from services.mt5.mt5_service import MT5Service
from services.notification.hub import NotificationHub
from core.strategy_loader import StrategyLoader
from services.cache import Cache

from .state import EngineState
from .controller import EngineController
from .node_engine import NodeEngine
from .policy import MarketSnapshot, StopReason, RunMode


_REFRESH_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
  return redis.call("EXPIRE", KEYS[1], ARGV[2])
else
  return 0
end
"""


def _identity_key(strategy: str, market: str, symbol: str) -> str:
    return f"{(strategy or '').strip()}:{(market or '').strip().lower()}:{(symbol or '').strip().upper()}"


def _bot_key(strategy: str, market: str, symbol: str, magic: int) -> str:
    return f"{_identity_key(strategy, market, symbol)}:{int(magic)}"


@dataclass(slots=True)
class TradeEngine:
    config: Any
    logger: Any
    dbm: Any
    threads: ThreadManager
    mt5: MT5Service
    cache: Cache

    manager_key: str = field(init=False)
    bots: Dict[str, Any] = field(default_factory=dict, init=False)

    notifier: Optional[NotificationHub] = field(init=False, default=None)
    controller: EngineController = field(init=False)

    _shutdown_lock: Any = field(default_factory=RLock, init=False, repr=False)
    _shutdown_in_progress: bool = field(default=False, init=False)
    _started: bool = field(default=False, init=False)

    state: EngineState = field(default=EngineState.STOPPED, init=False)

    _engine_lock_name: str = field(default="engine", init=False)
    _engine_lock_ttl: int = field(default=120, init=False)

    _engine_lock_token: Optional[str] = field(default=None, init=False)
    _refresh_script: Any = field(default=None, init=False, repr=False)

    _markets_with_bots: Set[str] = field(default_factory=set, init=False, repr=False)
    _market_poll_seconds: int = field(default=30, init=False, repr=False)

    # Registry/magic allocation cache.
    _magic_map_by_identity: Dict[str, int] = field(default_factory=dict, init=False, repr=False)

    # Redis command and status keys.
    _cmd_thread_name: str = field(default="EngineCommandListener", init=False)
    _status_key_name: str = field(default="engine:status", init=False)
    _cmd_key_name: str = field(default="engine:cmd", init=False)
    _last_status_ts: float = field(default=0.0, init=False, repr=False)
    _status_interval_sec: int = field(default=2, init=False, repr=False)

    # ----------------------------
    # INIT
    # ----------------------------
    def __post_init__(self):
        self.manager_key = f"{self.config.app.bot_name}_main"
        self._set_state(EngineState.STOPPED)

        # DB tables
        self.dbm.ensure_tables()
        self.dbm.create_manager_row(self.manager_key)

        # Bot registry sync and magic allocation. DB wins on restart.
        self._sync_registry_and_allocate_magics()

        # Redis compulsory
        self._refresh_script = self.cache.client().register_script(_REFRESH_LOCK_LUA)
        self._redis_required_ping()

        # Notifier optional
        try:
            self.notifier = NotificationHub.from_config(self.config.notify, self.logger)
        except Exception as e:
            self.logger.error(f"[Engine] NotificationHub init failed; notifications disabled: {e}")
            self.logger.debug(traceback.format_exc())
            self.notifier = None

        # Load bots (now includes magic-based keys)
        self._load_bots()
        if not self.bots:
            raise RuntimeError("[Engine] No bots loaded successfully from BOT_NODE_MAP.")

        # Markets-with-bots
        self._markets_with_bots = set()
        for b in self.bots.values():
            m = (getattr(b, "market", "") or "").lower().strip()
            if m:
                self._markets_with_bots.add(m)

        # Controller
        self.controller = EngineController(logger=self.logger)
        self.controller.set_engine_state(self.state)

        # Create & register NodeEngines for each bot
        for bot_key, bot in self.bots.items():
            market = (getattr(bot, "market", "") or "").lower().strip()
            symbol = str(getattr(bot, "symbol", "") or "").strip()
            node = NodeEngine(
                bot_key=bot_key,
                market=market,
                symbol=symbol,
                logger=self.logger,
                policy=self._build_policy_engine(),
                cache=self.cache,  # Lets NodeEngine store daily markers in Redis.
            )
            self.controller.register_node(node)

            # Attach node engine to bot so the bot loop can consult it.
            try:
                setattr(bot, "node_engine", node)
            except Exception:
                pass

        # System threads
        self._register_heartbeat()
        self._register_market_monitor()

        # Command listener thread (Redis).
        self._register_command_listener()

        # publish initial status
        self._publish_status(force=True)

    # ----------------------------
    # POLICY
    # ----------------------------
    def _build_policy_engine(self):
        from .policy import PolicyEngine
        return PolicyEngine.default(
            self.logger,
            halt_window_minutes=int(getattr(self.config.trading, "halt_window_minutes", 20) or 20)
        )

    # ----------------------------
    # REGISTRY + MAGIC
    # ----------------------------
    def _sync_registry_and_allocate_magics(self) -> None:
        bot_params = getattr(getattr(self.config, "bot_params", None), "values", {}) or {}
        base_magic = int(bot_params.get("magic", 0) or 0)
        if base_magic <= 0:
            raise RuntimeError("[Engine] BOT_PARAMS_JSON magic must be set to a positive integer.")

        items: list[tuple[str, str, str]] = []
        entries = self.config.botmap.entries or []
        for entry in entries:
            strategy = entry.class_name
            market = entry.market
            for sym in (entry.symbols or []):
                items.append((strategy, market, str(sym).upper().strip()))

        if not items:
            raise RuntimeError("[Engine] No bot mapping found (BOT_NODE_MAP empty).")

        alloc = self.dbm.sync_bot_registry_and_allocate_magics(
            botmap_identities=items,
            engine_magic_base=base_magic,
            range_size=10,
        )

        # cache identity->magic
        self._magic_map_by_identity = {str(k): int(v) for k, v in (alloc or {}).items()}

        self.logger.info(
            f"[Engine] Registry synced. base_magic={base_magic} bots={len(self._magic_map_by_identity)} "
            f"range={base_magic+1}..{base_magic+10}"
        )

    # ----------------------------
    # STATUS (Redis)
    # ----------------------------
    def _status_key(self) -> str:
        # keep consistent with Cache key format
        return self.cache.key(self._status_key_name)

    def _cmd_key(self) -> str:
        return self.cache.key(self._cmd_key_name)

    def get_status(self) -> Dict[str, Any]:
        # cheap introspection for API
        bots = []
        for k, b in self.bots.items():
            bots.append({
                "bot_key": k,
                "market": (getattr(b, "market", "") or "").lower().strip(),
                "symbol": str(getattr(b, "symbol", "") or "").strip(),
                "magic": int(getattr(b, "magic", 0) or 0),
                "owned_magics": (
                    [int(x) for x in b.owned_magics()]
                    if callable(getattr(b, "owned_magics", None))
                    else []
                ),
                "mode": str(getattr(b, "mode", "") or ""),
            })

        account = None
        try:
            account = self.mt5.account_snapshot()
        except Exception as e:
            account = {"ok": False, "error": str(e)}

        out = {
            "bot_name": str(getattr(self.config.app, "bot_name", "")),
            "state": self.state.value,
            "started": bool(self._started),
            "shutdown_in_progress": bool(self._shutdown_in_progress),
            "engine_lock_name": self._engine_lock_name,
            "engine_lock_ttl": int(self._engine_lock_ttl),
            "has_lock": bool(self._engine_lock_token),
            "bots_count": len(self.bots),
            "bots": bots,
            "account": account,
            "thread_status": [],
            "ts": int(time.time()),
        }

        try:
            out["thread_status"] = self.threads.list_status()
        except Exception:
            out["thread_status"] = []

        return out

    def _publish_status(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_status_ts) < float(self._status_interval_sec):
            return

        payload = self.get_status()
        try:
            self.cache.client().set(self._status_key(), json.dumps(payload), ex=30)
        except Exception:
            pass

        self._last_status_ts = now

    # ----------------------------
    # STATE
    # ----------------------------
    def _set_state(self, new_state: EngineState) -> None:
        old = getattr(self, "state", None)
        if old == new_state:
            return
        self.state = new_state
        try:
            if old is None:
                self.logger.info(f"[Engine] state -> {new_state.value}")
            else:
                self.logger.info(f"[Engine] state {old.value} -> {new_state.value}")
        except Exception:
            pass
        try:
            self.controller.set_engine_state(new_state)
        except Exception:
            pass

        # Publish status on state changes.
        self._publish_status(force=True)

    def _panic_shutdown(self, reason: str, exc: Optional[BaseException] = None) -> None:
        with self._shutdown_lock:
            if self.state in (EngineState.PANICKING, EngineState.STOPPING):
                return
            self._shutdown_in_progress = True
            self._set_state(EngineState.PANICKING)

        self.logger.error(f"[Engine] PANIC: {reason}" + (f" - {exc}" if exc else ""))

        def _do_stop():
            try:
                self.stop(system=True)
            except Exception:
                pass

        Thread(target=_do_stop, daemon=True).start()

    # ----------------------------
    # REDIS LOCK
    # ----------------------------
    def _redis_required_ping(self) -> None:
        self.cache.ping()

    def _acquire_engine_lock_or_die(self) -> None:
        acquired, token = self.cache.acquire_lock(self._engine_lock_name, ttl=self._engine_lock_ttl)
        if not acquired or not token:
            raise RuntimeError(f"Another engine is already running for BOT_NAME='{self.config.app.bot_name}'.")
        self._engine_lock_token = token

    def _refresh_engine_lock(self) -> None:
        if not self._engine_lock_token:
            raise RuntimeError("Engine lock token missing")
        lock_key = self.cache.key("lock", self._engine_lock_name)
        ok = self._refresh_script(keys=[lock_key], args=[self._engine_lock_token, int(self._engine_lock_ttl)])
        if int(ok) != 1:
            raise RuntimeError("Lost engine lock ownership")

    def _release_engine_lock(self) -> None:
        if not self._engine_lock_token:
            return
        try:
            self.cache.release_lock(self._engine_lock_name, self._engine_lock_token)
        finally:
            self._engine_lock_token = None

    # ----------------------------
    # LOAD BOTS (key includes magic)
    # ----------------------------
    def _load_bots(self):
        entries = self.config.botmap.entries
        if not entries:
            raise RuntimeError("[Engine] No bot mapping found.")

        for entry in entries:
            strategy_name = entry.class_name
            market = entry.market
            symbols = entry.symbols or []

            try:
                BotClass = StrategyLoader.load_from_db(
                    db=self.dbm.db,
                    logger=self.logger,
                    strategy_name=strategy_name
                )
            except Exception as e:
                self.logger.error(f"[Engine] Strategy '{strategy_name}' load failed: {e}")
                self.logger.debug(traceback.format_exc())
                continue

            for sym in symbols:
                sym_u = str(sym).strip()
                ik = _identity_key(strategy_name, market, sym_u)

                magic = self._magic_map_by_identity.get(ik)
                if magic is None:
                    self.logger.error(f"[Engine] No magic allocated for {ik} - skipping bot.")
                    continue

                key = _bot_key(strategy_name, market, sym_u, magic)

                try:
                    # BOT_PARAMS_JSON is parsed once into config and passed through unchanged.
                    # Strategies can read arbitrary keys from self.bot_params without core config edits.
                    bot_params = dict(getattr(getattr(self.config, "bot_params", None), "values", {}) or {})

                    bot = BotClass(
                        mt5=self.mt5,
                        config=self.config,
                        magic=int(magic),
                        notifier=self.notifier,
                        db=self.dbm,
                        logger=self.logger,
                        market=market,
                        symbol=sym_u,
                        cache=self.cache,
                        bot_params=bot_params,
                    )

                    # Override bot magic after init.
                    try:
                        setattr(bot, "magic", int(magic))
                    except Exception:
                        pass

                    # helpful metadata
                    try:
                        setattr(bot, "identity_key", ik)
                    except Exception:
                        pass

                    self.bots[key] = bot

                except Exception as e:
                    self.logger.error(f"[Engine] Bot init failed {strategy_name}:{sym_u} - {e}")
                    self.logger.debug(traceback.format_exc())

    # ----------------------------
    # THREAD REGISTER
    # ----------------------------
    def _safe_register(self, spec: ThreadSpec) -> None:
        try:
            self.threads.register(spec)
        except ValueError:
            pass

    # ----------------------------
    # HEARTBEAT
    # ----------------------------
    def _manager_heartbeat(self, stop_event):
        redis_interval = max(2, int(self._engine_lock_ttl / 2))
        db_interval = 60
        next_db = time.time()

        while not stop_event.is_set():
            if self.state in (EngineState.STOPPING, EngineState.PANICKING):
                break

            now = time.time()
            if now >= next_db:
                try:
                    self.dbm.update_last_seen(self.manager_key)
                except Exception:
                    try:
                        self.dbm.increment_crash(self.manager_key)
                    except Exception:
                        pass
                next_db = now + db_interval

            try:
                self.cache.heartbeat(status="running")
                self._refresh_engine_lock()
            except Exception as e:
                self._panic_shutdown("Redis heartbeat/lock refresh failed", e)
                break

            # Keep status fresh.
            self._publish_status()

            stop_event.wait(redis_interval)

    def _register_heartbeat(self):
        self._safe_register(ThreadSpec(
            name="ManagerHeartbeat",
            target=self._manager_heartbeat,
            group="system",
            daemon=True,
            restart=True
        ))

    # ----------------------------
    # MARKET SNAPSHOTS
    # ----------------------------
    def _read_market_snapshots(self) -> list[MarketSnapshot]:
        raw = self.mt5.check_market_status() or []
        snaps: list[MarketSnapshot] = []
        for d in raw:
            m = (d.get("market") or "").lower().strip()
            if not m:
                continue
            snaps.append(MarketSnapshot(
                market=m,
                is_open=d.get("is_open"),
                minutes_to_close=d.get("minutes_to_close"),
                minutes_to_open=d.get("minutes_to_open"),
                next_open_utc=d.get("next_open_utc"),
                next_close_utc=d.get("next_close_utc"),
            ))
        return snaps

    # ----------------------------
    # APPLY DECISIONS TO BOTS
    # ----------------------------
    def _apply_decisions(self, decisions: Dict[str, Any]) -> None:
        for bot_key, info in decisions.items():
            bot = self.bots.get(bot_key)
            if not bot:
                continue

            mode: RunMode = info["mode"]

            if mode == RunMode.PANIC:
                self._panic_shutdown(f"Policy PANIC for {bot_key}", RuntimeError(str(info.get("reason"))))
                return

            if mode == RunMode.STOP:
                # STOP means exit loop gracefully (no liquidation).
                reason = str(info.get("reason") or "stop")
                # Prefer bot.soft_stop() if present, otherwise fall back to bot.stop()
                fn = getattr(bot, "soft_stop", None)
                if callable(fn):
                    fn(reason=reason)
                else:
                    bot.stop(reason=reason)
                continue

            if mode == RunMode.SLEEP:
                sleep_s = int(info.get("sleep_seconds") or 0)
                if sleep_s > 0:
                    try:
                        setattr(bot, "_sleep_interval_sec", sleep_s)
                    except Exception:
                        pass
                bot.set_mode(BotRunMode.SLEEP, reason=str(info.get("reason") or "sleep"))
                continue

            if mode == RunMode.MANAGE_ONLY:
                bot.set_mode(BotRunMode.MANAGE_ONLY, reason=str(info.get("reason") or "manage_only"))
                continue

            if mode == RunMode.TRADING:
                try:
                    cur = getattr(bot, "mode", None)
                    if cur is not None and str(cur) != str(BotRunMode.TRADING):
                        bot.set_mode(BotRunMode.WARMUP, reason="enter_trading_warmup")
                        try:
                            setattr(bot, "_warmup_cycles_left", 1)
                        except Exception:
                            pass
                    else:
                        bot.set_mode(BotRunMode.TRADING, reason="trading")
                except Exception:
                    bot.set_mode(BotRunMode.TRADING, reason="trading")
                continue

    # ----------------------------
    # MARKET MONITOR LOOP
    # ----------------------------
    def _market_monitor(self, stop_event):
        while not stop_event.is_set():
            if self.state in (EngineState.STOPPING, EngineState.PANICKING):
                break

            try:
                snaps = self._read_market_snapshots()
                self.controller.update_many_market_snapshots(snaps)

                decisions = self.controller.decide_all()
                self._apply_decisions(decisions)

                if self.controller.should_connect_mt5(decisions):
                    try:
                        self.mt5.ensure_connection()
                    except Exception:
                        pass
                else:
                    try:
                        self.mt5.disconnect()
                    except Exception:
                        pass

            except Exception as e:
                self.logger.error(f"[MarketMonitor] error: {e}")
                self.logger.debug(traceback.format_exc())
                self._panic_shutdown("MarketMonitor crashed", e)
                break

            # Publish status regularly.
            self._publish_status()

            stop_event.wait(int(self._market_poll_seconds))

    def _register_market_monitor(self):
        self._safe_register(ThreadSpec(
            name="MarketMonitor",
            target=self._market_monitor,
            group="system",
            daemon=True,
            restart=True
        ))

    # ----------------------------
    # COMMAND LISTENER (Redis)
    # ----------------------------
    def _register_command_listener(self):
        self._safe_register(ThreadSpec(
            name=self._cmd_thread_name,
            target=self._command_listener,
            group="system",
            daemon=True,
            restart=True
        ))

    def _command_listener(self, stop_event):
        """
        Reads commands from Redis list (blocking-ish poll):
          LPUSH <cmd_key> '{"cmd":"start"}'
          LPUSH <cmd_key> '{"cmd":"stop","who":"user"}'
          LPUSH <cmd_key> '{"cmd":"panic","reason":"manual"}'
        """
        r = self.cache.client()
        cmd_key = self._cmd_key()

        while not stop_event.is_set():
            try:
                # BRPOP returns (key, value) or None on timeout
                item = r.brpop(cmd_key, timeout=1)
                if not item:
                    # Keep status fresh.
                    self._publish_status()
                    continue

                raw = item[1]
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8", errors="ignore")

                try:
                    msg = json.loads(raw) if raw else {}
                except Exception:
                    msg = {"cmd": str(raw)}

                cmd = (msg.get("cmd") or msg.get("command") or "").strip().lower()
                if not cmd:
                    continue

                if cmd == "start":
                    try:
                        self.start()
                    except Exception as e:
                        self.logger.error(f"[EngineCmd] start failed: {e}")

                elif cmd == "stop":
                    who = (msg.get("who") or "user").strip().lower()
                    if who == "system":
                        self.stop(system=True)
                    elif who == "admin":
                        self.stop(admin=True)
                    else:
                        self.stop(user=True)

                elif cmd == "panic":
                    reason = str(msg.get("reason") or "manual panic")
                    self._panic_shutdown(reason)

                                # -------------------------
                # BOT COMMANDS (per-bot control)
                # These commands are runtime control (engine stays running).
                #
                # Expected payloads:
                #   {"cmd":"bot_stop","bot_key":"...","who":"admin|user|system"}
                #   {"cmd":"bot_resume","bot_key":"..."}
                #   {"cmd":"bot_sleep","bot_key":"...","seconds":300}
                #   {"cmd":"bot_mode","bot_key":"...","mode":"manage_only|trading|sleep"}
                # -------------------------
                elif cmd == "bot_stop":
                    bot_key = str(msg.get("bot_key") or "").strip()
                    who = str(msg.get("who") or "admin").strip().lower()

                    if not bot_key:
                        self.logger.warning("[EngineCmd] bot_stop missing bot_key")
                    elif bot_key not in self.bots:
                        self.logger.warning(f"[EngineCmd] bot_stop unknown bot_key={bot_key}")
                    else:
                        reason = StopReason.ADMIN_STOP
                        if who == "system":
                            reason = StopReason.SYSTEM_STOP
                        elif who == "user":
                            reason = StopReason.USER_STOP

                        try:
                            self.controller.stop_node(bot_key, reason=reason)
                            self.logger.info(f"[EngineCmd] bot_stop ok bot_key={bot_key} who={who}")
                        except Exception as e:
                            self.logger.error(f"[EngineCmd] bot_stop failed bot_key={bot_key}: {e}")

                elif cmd == "bot_resume":
                    bot_key = str(msg.get("bot_key") or "").strip()

                    if not bot_key:
                        self.logger.warning("[EngineCmd] bot_resume missing bot_key")
                    elif bot_key not in self.bots:
                        self.logger.warning(f"[EngineCmd] bot_resume unknown bot_key={bot_key}")
                    else:
                        try:
                            self.controller.resume_node(bot_key)
                            self.logger.info(f"[EngineCmd] bot_resume ok bot_key={bot_key}")
                        except Exception as e:
                            self.logger.error(f"[EngineCmd] bot_resume failed bot_key={bot_key}: {e}")

                elif cmd == "bot_sleep":
                    bot_key = str(msg.get("bot_key") or "").strip()
                    seconds = int(msg.get("seconds") or 0)

                    if not bot_key:
                        self.logger.warning("[EngineCmd] bot_sleep missing bot_key")
                    elif bot_key not in self.bots:
                        self.logger.warning(f"[EngineCmd] bot_sleep unknown bot_key={bot_key}")
                    elif seconds <= 0:
                        self.logger.warning(f"[EngineCmd] bot_sleep invalid seconds={seconds}")
                    else:
                        try:
                            self.controller.sleep_node(bot_key, seconds=seconds)
                            self.logger.info(f"[EngineCmd] bot_sleep ok bot_key={bot_key} seconds={seconds}")
                        except Exception as e:
                            self.logger.error(f"[EngineCmd] bot_sleep failed bot_key={bot_key}: {e}")

                elif cmd == "bot_mode":
                    bot_key = str(msg.get("bot_key") or "").strip()
                    mode = str(msg.get("mode") or "").strip().lower()

                    if not bot_key:
                        self.logger.warning("[EngineCmd] bot_mode missing bot_key")
                    elif bot_key not in self.bots:
                        self.logger.warning(f"[EngineCmd] bot_mode unknown bot_key={bot_key}")
                    elif mode not in ("manage_only", "trading", "sleep"):
                        self.logger.warning(f"[EngineCmd] bot_mode invalid mode={mode}")
                    else:
                        try:
                            self.controller.set_node_mode(bot_key, mode=mode)
                            self.logger.info(f"[EngineCmd] bot_mode ok bot_key={bot_key} mode={mode}")
                        except Exception as e:
                            self.logger.error(f"[EngineCmd] bot_mode failed bot_key={bot_key}: {e}")

                else:
                    self.logger.warning(f"[EngineCmd] Unknown cmd: {cmd}")

                self._publish_status(force=True)

            except Exception as e:
                try:
                    self.logger.error(f"[EngineCmd] listener error: {e}")
                    self.logger.debug(traceback.format_exc())
                except Exception:
                    pass
                time.sleep(1)

    # ----------------------------
    # BOT WRAPPER
    # ----------------------------
    def _wrap_bot(self, bot):
        def runner(stop_event):
            try:
                bot.run(stop_event=stop_event)
            except BotCriticalError as e:
                self._panic_shutdown("BotCriticalError", e)
            except Exception as ex:
                self._panic_shutdown("Unexpected bot exception", ex)
        return runner

    # ----------------------------
    # START / STOP
    # ----------------------------
    def start(self):
        with self._shutdown_lock:
            if self.state in (EngineState.STARTING, EngineState.RUNNING, EngineState.STOPPING, EngineState.PANICKING):
                return
            self._set_state(EngineState.STARTING)

        self._redis_required_ping()
        self._acquire_engine_lock_or_die()

        # Register bot threads (once)
        for key, bot in self.bots.items():
            try:
                reset_fn = getattr(bot, "reset_runtime_state", None)
                if callable(reset_fn):
                    reset_fn()
            except Exception as e:
                self.logger.warning(f"[Engine] Bot runtime reset failed for {key}: {e}")

            self._safe_register(ThreadSpec(
                name=f"Bot-{key}",
                target=self._wrap_bot(bot),
                group="bots",
                daemon=True,
                restart=False
            ))

        # Start all bot threads
        for key in self.bots.keys():
            try:
                self.threads.start(f"Bot-{key}")
            except Exception:
                pass

        # Start system threads
        try:
            self.threads.start("ManagerHeartbeat")
        except Exception:
            pass
        try:
            self.threads.start("MarketMonitor")
        except Exception:
            pass
        try:
            self.threads.start(self._cmd_thread_name)
        except Exception:
            pass

        with self._shutdown_lock:
            self._started = True
            self._shutdown_in_progress = False
            self._set_state(EngineState.RUNNING)

        self._publish_status(force=True)

    def stop(self, *, system=False, admin=False, user=False):
        with self._shutdown_lock:
            if self.state in (EngineState.STOPPING, EngineState.STOPPED):
                return
            if self.state != EngineState.PANICKING:
                self._set_state(EngineState.STOPPING)

        if system:
            self.controller.broadcast_stop(StopReason.SYSTEM_STOP)
        if admin:
            self.controller.broadcast_stop(StopReason.ADMIN_STOP)
        if user:
            self.controller.broadcast_stop(StopReason.USER_STOP)

        if not (system or admin or user):
            self.controller.broadcast_stop(StopReason.USER_STOP)

        try:
            self.threads.stop_all(group="bots")
        except Exception:
            pass

        try:
            self.threads.stop("MarketMonitor")
        except Exception:
            pass
        try:
            self.threads.stop("ManagerHeartbeat")
        except Exception:
            pass
        try:
            self.threads.stop(self._cmd_thread_name)
        except Exception:
            pass

        try:
            self.mt5.disconnect()
        except Exception:
            pass

        self._release_engine_lock()

        with self._shutdown_lock:
            self._started = False
            self._shutdown_in_progress = False
            self._set_state(EngineState.STOPPED)

        self._publish_status(force=True)
