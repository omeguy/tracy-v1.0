# core/engine/controller.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Any, Optional, Iterable, Tuple
import time

from .state import EngineState
from .node_engine import NodeEngine, BotState
from .policy import (
    MarketSnapshot,
    StopReason,
    RunMode,
)


@dataclass(slots=True)
class EngineController:
    """
    Single broadcast / coordination layer.

    Responsibilities:
    - Hold NodeEngine for each bot (bot_key -> NodeEngine)
    - Receive market snapshots (from MT5Service via main engine)
    - Broadcast snapshots to all relevant NodeEngines
    - Broadcast stop signals (PANIC / WEEKEND / MARKET_CLOSED / ADMIN / USER)
    - Produce per-bot "desired run mode" decisions for engine to act on
      (start/stop thread, and connect/disconnect MT5 based on any bot needing trading)
    """

    logger: Any

    # Node engines for bots
    nodes: Dict[str, NodeEngine] = field(default_factory=dict)

    # Main engine state reference (set by TradeEngine)
    engine_state: EngineState = field(default=EngineState.STOPPED)

    # last snapshots by market name
    last_market: Dict[str, MarketSnapshot] = field(default_factory=dict, repr=False)

    # last stop reason broadcast
    last_stop_reason: Optional[StopReason] = field(default=None, repr=False)

    # cached "weekend" so we don't compute repeatedly
    _last_weekend_check_ts: float = field(default=0.0, init=False, repr=False)
    _cached_is_weekend: bool = field(default=False, init=False, repr=False)

    # -------------------------------------------------
    # Per-bot runtime overrides (bot commands)
    # -------------------------------------------------
    _forced_mode: Dict[str, str] = field(default_factory=dict, init=False, repr=False)         # bot_key -> "manage_only"|"trading"|"sleep"
    _forced_sleep_until: Dict[str, float] = field(default_factory=dict, init=False, repr=False)  # bot_key -> unix_ts

    # ---------------------------------------
    # Registration
    # ---------------------------------------
    def register_node(self, node: NodeEngine) -> None:
        self.nodes[node.bot_key] = node

    def register_many(self, items: Iterable[Tuple[str, NodeEngine]]) -> None:
        for k, node in items:
            self.nodes[k] = node

    # ---------------------------------------
    # Engine state + stop broadcasts
    # ---------------------------------------
    def set_engine_state(self, state: EngineState) -> None:
        self.engine_state = state

    def broadcast_stop(self, reason: StopReason) -> None:
        """
        Broadcast stop reason to all nodes.
        - PANIC always forces close behavior (policy decides but PANIC => close all).
        """
        self.last_stop_reason = reason
        for node in self.nodes.values():
            node.signal_stop(reason)

    def clear_stop(self) -> None:
        """
        Not used by default (controlled systems usually require manual restart),
        but kept for future.
        """
        self.last_stop_reason = None
        for node in self.nodes.values():
            node.clear_stop()

    # ---------------------------------------
    # Market snapshots
    # ---------------------------------------
    def update_market_snapshot(self, snap: MarketSnapshot) -> None:
        """
        Called by TradeEngine when it refreshes MT5Service market status.
        """
        m = (snap.market or "").lower().strip()
        if not m:
            return
        self.last_market[m] = snap

        # Broadcast to all nodes of same market
        for node in self.nodes.values():
            if (node.market or "").lower().strip() == m:
                node.set_market_snapshot(snap)

    def update_many_market_snapshots(self, snaps: Iterable[MarketSnapshot]) -> None:
        for s in snaps:
            self.update_market_snapshot(s)

    # ---------------------------------------
    # Decisions (the main value)
    # ---------------------------------------
    def decide_all(self) -> Dict[str, Any]:
        """
        Returns a map:
          bot_key -> {
              "mode": RunMode,
              "should_run_thread": bool,
              "should_trade": bool,
              "should_connect_mt5": bool (computed later globally),
              "sleep_seconds": int,
              "close_on_stop": bool,
              "reason": str,
          }

        Important:
        - This does NOT start/stop threads (engine does).
        - This does NOT connect/disconnect MT5 directly (engine does).
        """
        is_weekend = self._is_weekend_cached()

        per_bot: Dict[str, Any] = {}

        for node in self.nodes.values():
            # -------------------------------------------------
            # Apply forced overrides BEFORE policy decide()
            # This is what makes bot commands "stick".
            # -------------------------------------------------
            forced = (self._forced_mode or {}).get(node.bot_key)

            if forced == "manage_only":
                try:
                    node._set_state(BotState.MANAGE_ONLY)
                except Exception:
                    pass

            elif forced == "sleep":
                until = float((self._forced_sleep_until or {}).get(node.bot_key, 0) or 0)
                if until > time.time():
                    try:
                        node._sleep_until_ts = until
                    except Exception:
                        pass
                    try:
                        node._set_state(BotState.SLEEPING)
                    except Exception:
                        pass
                else:
                    # sleep expired => clear override
                    try:
                        self._forced_mode.pop(node.bot_key, None)
                        self._forced_sleep_until.pop(node.bot_key, None)
                    except Exception:
                        pass

            elif forced == "trading":
                # trading override means clear any forced stop and allow policy to run.
                # (Policy still decides, but this removes "stuck stop/sleep" behavior.)
                try:
                    node.clear_stop()
                except Exception:
                    pass

            d = node.decide(now_is_weekend=is_weekend, any_bot_should_trade=False)

            # -------------------------------------------------
            # If forced mode is active, override the effective mode
            # without mutating PolicyDecision, which is frozen.
            # -------------------------------------------------
            effective_mode = d.mode
            forced_after = (self._forced_mode or {}).get(node.bot_key)
            if forced_after == "manage_only":
                effective_mode = RunMode.MANAGE_ONLY
            elif forced_after == "sleep":
                effective_mode = RunMode.SLEEP
            elif forced_after == "trading":
                effective_mode = RunMode.TRADING

            should_run_thread = effective_mode in (RunMode.TRADING, RunMode.MANAGE_ONLY, RunMode.SLEEP)

            per_bot[node.bot_key] = {
                "mode": effective_mode,
                "should_run_thread": should_run_thread,
                "should_trade": (effective_mode == RunMode.TRADING),
                "sleep_seconds": int(getattr(d, "sleep_seconds", 0) or 0),
                "close_on_stop": node.should_close_positions_on_stop(),
                "stop_reason": (node.stop_reason().value if node.stop_reason() else None),
                "bot_state": node.state_str(),
                "market": node.market,
                "symbol": node.symbol,
                "reason": getattr(d, "reason", None),
            }

        return per_bot

    def should_connect_mt5(self, decisions: Dict[str, Any]) -> bool:
        """
        Connect MT5 only while at least one bot is active enough to need live MT5 access.
        Sleeping/stopped bots should not keep MT5 connected.
        """
        mt5_modes = {RunMode.TRADING, RunMode.MANAGE_ONLY}
        return any(v.get("mode") in mt5_modes for v in decisions.values())

    # ---------------------------------------
    # Internal helpers
    # ---------------------------------------
    def _is_weekend_cached(self) -> bool:
        """
        Cached check (once every 60s).
        This avoids calling datetime repeatedly in tight loops.
        """
        now = time.time()
        if now - self._last_weekend_check_ts < 60:
            return self._cached_is_weekend

        self._last_weekend_check_ts = now
        # weekend detection is local-time sensitive; keep it simple:
        # if you later need broker-time, we can adjust.
        import datetime
        wd = datetime.datetime.now().weekday()  # Mon=0 ... Sun=6
        self._cached_is_weekend = wd >= 5
        return self._cached_is_weekend

    # -------------------------------------------------
    # Per-bot runtime overrides (bot commands)
    # -------------------------------------------------

    def _get_nodes_map(self):
        # Try common attribute names without forcing refactors.
        for name in ("nodes", "_nodes", "node_map", "_node_map"):
            m = getattr(self, name, None)
            if isinstance(m, dict):
                return m
        return None

    def _get_node(self, bot_key: str):
        m = self._get_nodes_map()
        if not m:
            return None
        return m.get(bot_key)

    def stop_node(self, bot_key: str, *, reason: StopReason) -> None:
        node = self._get_node(bot_key)
        if not node:
            return
        node.signal_stop(reason)

        # If you hard-stop a bot, also clear forced mode so it doesn't "fight" the stop.
        try:
            self._forced_mode.pop(bot_key, None)
            self._forced_sleep_until.pop(bot_key, None)
        except Exception:
            pass

    def resume_node(self, bot_key: str) -> None:
        node = self._get_node(bot_key)
        if not node:
            return
        node.clear_stop()

        # Resume means remove forced constraints and let policy decide normally.
        try:
            self._forced_mode.pop(bot_key, None)
            self._forced_sleep_until.pop(bot_key, None)
        except Exception:
            pass

    def sleep_node(self, bot_key: str, *, seconds: int) -> None:
        node = self._get_node(bot_key)
        if not node:
            return
        try:
            seconds = int(seconds)
        except Exception:
            seconds = 0
        if seconds <= 0:
            return

        until = time.time() + seconds

        # Record override (sticky)
        try:
            self._forced_mode[bot_key] = "sleep"
            self._forced_sleep_until[bot_key] = float(until)
        except Exception:
            pass

        # Force sleep timer directly on NodeEngine (minimal change, no bot edits)
        try:
            node._sleep_until_ts = float(until)
        except Exception:
            pass
        try:
            node._set_state(BotState.SLEEPING)
        except Exception:
            # fallback: if enum access differs, at least set stop_reason none and let policy decide
            pass

    def set_node_mode(self, bot_key: str, *, mode: str) -> None:
        node = self._get_node(bot_key)
        if not node:
            return

        m = (mode or "").strip().lower()

        # Record override (sticky)
        try:
            self._forced_mode[bot_key] = m
        except Exception:
            pass

        if m == "manage_only":
            try:
                node._set_state(BotState.MANAGE_ONLY)
            except Exception:
                pass
            return

        if m == "sleep":
            try:
                node._set_state(BotState.SLEEPING)
            except Exception:
                pass
            return

        if m == "trading":
            # trading means: clear stop (if any) and let policy run normally
            try:
                node.clear_stop()
            except Exception:
                pass
            try:
                node._set_state(BotState.RUNNING)
            except Exception:
                pass
            return
